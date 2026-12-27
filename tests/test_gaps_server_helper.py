"""scripts/server_helper.py: what the mutation check found untested. With the faked machine of test_server_helper.py."""
import io
import json
import os
import pwd
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from test_server_helper import UNIT, base, cli, halfway, helper, log, state, turns, up, upgrade  # noqa: E402, F401
from test_server_requests import (  # noqa: E402, F401 - some are fixtures
    BUILT,
    GOOD,
    ONE,
    TWO,
    ask,
    data,
    last,
    prepare,
    records,
    said,
    server,
    upgraded,
)
from test_server_upkeep import NEW, OLD, backups, do, image_in_use, no_real_fsync, ready, su  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
LOCK = "signalweave.env"


def notes(h):
    return h.home() / ".local/state/signalweave/signalweave"


def test_the_limits_are_those_that_the_documents_name():
    assert (sh.EVERY_S, sh.STOPPED_S, sh.OFTEN_S, sh.SELDOM_S, sh.GIVE_UP_S, sh.ADDRESS_S) == (15, 60, 600, 300, 3600,
                                                                                               1800)
    assert (sh.TRIES, sh.AGAIN_S, su.LOG_BYTES, sh.NO_INSTALL, sh.OPEN_S, sh.TELL_S) == (3, 60, 10**6, 78, 600, 60)
    assert sh.SAY_AGAIN_S == 21600
    assert sh.APART_S == {"backup": 43200, "change": 3600}
    assert (sh.BACK_DAYS, sh.MAX_BACKUPS, sh.FLOOR, sh.REFUSALS) == (7, 8, 2147483648, 20)


def test_the_script_runs_as_the_unit_starts_it(tmp_path):
    got = subprocess.run([sys.executable, "-I", str(sh.ROOT / "scripts/server_helper.py"), "status", "--project",
                          "no-such-project"], capture_output=True, text=True, env={"HOME": str(tmp_path)}, cwd=tmp_path)
    assert got.returncode == 1 and "There is no helper for the project no-such-project" in got.stdout, got.stderr


# --------------------------------------------------------------------------------------- a command in a container

def test_small_leaves_nothing_behind(monkeypatch):
    made, popen = [], subprocess.Popen
    monkeypatch.setattr(sh.subprocess, "Popen", lambda *a, **k: made.append(popen(*a, **k)) or made[-1])
    host = sh.Host()
    assert host.small(["sh", "-c", "printf 12345; exec >&-; sleep 0.3"], "", most=5) == "12345"
    began = time.monotonic()
    with pytest.raises(UnicodeEncodeError):
        host.small(["sleep", "20"], "\ud800")
    assert time.monotonic() - began < 10
    assert [p.returncode for p in made] == [0, -signal.SIGKILL] and all(p.stdout.closed for p in made)
    made[0].wait()
    for t in threading.enumerate():
        if isinstance(t, threading.Timer):
            t.join(5)  # one that was cancelled ends at once
    assert not [t for t in threading.enumerate() if isinstance(t, threading.Timer)]


def test_the_log_goes_to_the_journal_too(server):  # noqa: F811
    class Out(io.StringIO):
        flushed = ""

        def flush(self):
            self.flushed = self.getvalue()
    out = Out()
    sh.Log(server.tmp / "x.log", server.now, out).write("hello")
    assert out.flushed.endswith("Z hello\n") and out.flushed == (server.tmp / "x.log").read_text()


@pytest.mark.parametrize("age, fine", [(-61, False), (-60, True), (599, True), (600, False), (601, False)])
def test_how_old_a_request_may_be(server, age, fine):  # noqa: F811
    asked = sh.datetime.strptime(GOOD["asked"], sh.STAMP).replace(tzinfo=sh.timezone.utc)
    assert bool(sh.request_in(json.dumps(GOOD), asked + timedelta(seconds=age))) == fine


def test_a_careful_command_builds_nothing(server):  # noqa: F811
    work = sh.Careful(server, server, project="signalweave", env_file=server.tmp / LOCK, root=sh.ROOT)
    with pytest.raises(su.Stop):
        work.build()
    assert work.cause == "image_gone" and "podman build" not in {" ".join(a[:2]) for a in server.argv}


# --------------------------------------------------------------------------------------- what somebody stopped

def test_the_start_of_the_machine_is_noted_at_once(server):  # noqa: F811
    server.power()
    helper(server)
    got = state(server, "running.json")
    assert got["boot"] == server.boot() and got["starting"] is True


def test_notes_that_cannot_be_written_are_told_once(server, monkeypatch):  # noqa: F811
    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su, "keep", full)
    server.power()
    turns(server, 4)
    assert log(server).count("running.json could not be written") == 1


def test_each_service_has_to_be_stopped_for_a_minute_itself(server):  # noqa: F811
    one = turns(server, 1)
    server.services["api"]["running"] = False
    turns(server, 3, one)
    server.services["edge"]["running"] = False
    turns(server, 1, one)
    assert one.wanted == {"mqtt", "core", "api", "edge"}
    turns(server, 1, one)  # a minute after the first look that missed it
    assert one.wanted == {"mqtt", "core", "edge"}
    assert "api was stopped, so it will not be started" in log(server)


def test_what_a_command_stopped_begins_to_count_when_it_has_ended(server):  # noqa: F811
    one = turns(server, 1)
    server.services["core"]["running"] = False
    with sh.si.alone(server.tmp / LOCK):
        turns(server, 5, one)
    turns(server, 3, one)
    assert "core" in one.wanted
    turns(server, 3, one)
    assert "core" not in one.wanted


def test_what_a_command_that_was_cut_off_stopped_begins_to_count_when_that_is_settled(server):  # noqa: F811
    one = turns(server, 1)
    server.services["core"]["running"] = False
    turns(server, 1, one)
    su.keep(notes(server) / su.JOURNAL, {"stage": "switching", "by": None, "boot": server.boot()})
    turns(server, 8, one)
    su.keep(notes(server) / su.JOURNAL, {"stage": "ended"})
    turns(server, 2, one)
    assert "core" in one.wanted


# --------------------------------------------------------------------------------------- the start after a reboot

def test_the_start_has_an_order_and_says_what_it_did(server):  # noqa: F811
    server.services = {s: server.services[s] for s in ("edge", "api", "core", "mqtt")}
    server.power()
    turns(server, 3)
    (start,) = [a for a in server.argv if a[1] == "start"]
    assert [i.partition("-")[0] for i in start[2:]] == ["mqtt", "core", "api", "edge"]
    assert "Started: mqtt, core, api, edge." in log(server) and "Running: api, core, edge, mqtt." in log(server)


def test_a_start_that_did_not_work_is_told(server):  # noqa: F811
    server.power()
    server.fail["podman start"] = lambda h: (125, "")
    turns(server, 2)
    assert "Could not be started yet: mqtt, core, api, edge." in log(server) and "Started:" not in log(server)


def test_nothing_is_started_while_somebody_works(server):  # noqa: F811
    server.power()
    with sh.si.alone(server.tmp / LOCK):
        one = turns(server, 3)
        assert not up(server)
    turns(server, 1, one)
    assert len(up(server)) == 4


def test_a_server_whose_containers_are_gone_runs_nothing(server):  # noqa: F811
    server.power()
    server.services.clear()
    one = turns(server, 30)
    assert one.starting and "Running" not in log(server)  # podman may be wrong
    turns(server, 12, one)
    assert "Without a container, so not started: api, core, edge, mqtt." in log(server)
    assert "Running: nothing." in log(server)
    turns(server, 1, one)
    assert not one.starting


def test_containers_that_need_each_other_do_not_hold_it_up(server):  # noqa: F811
    server.needs = {"core": ("api",), "api": ("core",)}
    server.power()
    turns(server, 2)
    assert len(up(server)) == 4


# --------------------------------------------------------------------------------------- a command that was cut off

def test_a_server_that_was_only_stopped_is_started_at_once_and_once(server):  # noqa: F811
    server.power()
    path = notes(server) / su.JOURNAL
    su.keep(path, {"stage": "stopped", "by": None, "boot": "before"})
    with sh.si.alone(server.tmp / LOCK):
        turns(server, 1)
        assert not up(server) and su.kept(path)["stage"] == "stopped"
    one = turns(server, 1)
    assert len(up(server)) == 4 and su.kept(path)["stage"] == "stopped"  # until they were seen running
    turns(server, 1, one)
    assert su.kept(path)["stage"] == "ended" and not one.starting
    assert "was cut off. The server is started as it was" in log(server)
    assert one.settled() is True


@pytest.mark.parametrize("stage", ["ended", "person"])
def test_a_journal_that_cannot_be_written(server, monkeypatch, stage):  # noqa: F811
    one, path = helper(server), notes(server) / su.JOURNAL
    su.keep(path, {"stage": "switching"})

    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su, "keep", full)
    assert one.close({"stage": stage}) == (stage == "ended")
    assert path.exists() == (stage == "person") and ("upkeep.json could not be written" in log(server)) == (
        stage == "person")


def test_a_way_back_says_that_it_worked_and_counts_as_settled(server):  # noqa: F811
    halfway(server)
    server.power()
    one = helper(server)
    before = one.eyes
    assert one.settled() is True and one.eyes is not before and not server.interrupted()
    assert "The version before the upgrade runs again." in log(server)
    turns(server, 2, one)
    assert not one.starting


def test_a_way_back_that_failed_waits_a_minute_and_is_not_settled(server):  # noqa: F811
    halfway(server)
    server.power()
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    server.fail["recover"] = lambda h: (125, "Error: no")
    one = helper(server)
    assert not one.settled() and "upgrade runs again" not in log(server)
    waited = 0
    tries, began = 0, server.clock
    while not tries:
        server.clock += 5
        calls = len(server.argv)
        one.settled()
        tries = sum("recover" in " ".join(map(str, a)) for a in server.argv[calls:])
        waited = waited if tries else server.clock - began
    assert 45 <= waited <= 65


@pytest.mark.parametrize("change, says", [
    ({"along": {}}, "changed since, so the way back is not begun"), ({"tries": 3}, "was tried and did not end")])
def test_why_a_way_back_is_left_to_a_person(server, change, says):  # noqa: F811
    halfway(server)
    server.power()
    su.keep(notes(server) / su.JOURNAL, state(server, "upkeep.json") | change)
    one = helper(server)
    turns(server, 1, one)
    assert says in log(server) and state(server, "upkeep.json")["stage"] == "person"


def test_settings_that_cannot_be_read_are_told(server):  # noqa: F811
    halfway(server)
    server.power()
    (server.tmp / LOCK).unlink()
    turns(server, 2)
    assert log(server).count(LOCK) == 1 and state(server, "upkeep.json")["stage"] == "switching"


# --------------------------------------------------------------------------------------- the dashboard

def test_nothing_is_asked_while_core_is_away(server):  # noqa: F811
    server.services["core"]["running"] = False
    turns(server, 2)
    assert "exec" not in {a[1] for a in server.argv if a[0] == "podman"} - {"inspect"}


def test_the_dashboard_hears_from_it_once_a_minute(server):  # noqa: F811
    one, heard = helper(server), []
    for _ in range(9):
        turns(server, 1, one)
        heard.append(said(server)["helper"]["at"][14:19])
    assert heard == ["00:00"] * 4 + ["01:00"] * 4 + ["02:00"]


def test_the_dashboard_hears_what_is_done_before_it_begins(server):  # noqa: F811
    note, seen = prepare(server), []
    server.fail["podman-compose"] = lambda h: seen.append(said(h)["helper"]["doing"])
    ask(server, "upgrade", note["offer"])
    turns(server, 1)
    assert seen[0] == {"id": ONE, "action": "upgrade"}


def test_newer_scripts_are_told(server, monkeypatch):  # noqa: F811
    prepare(server)
    monkeypatch.setattr(sh, "LOADED", {})
    turns(server, 1)
    assert "The helper starts anew with them." in log(server)


def test_what_could_not_be_written_down_was_not_begun(server, monkeypatch):  # noqa: F811
    keep = su.keep

    def full(path, what):
        if path.name == sh.ASKED:
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    ask(server, "backup")
    one = turns(server, 3)
    assert "doing" not in one.mem and "last" not in one.mem and "not_done" not in log(server)


def test_an_upgrade_that_leaves_the_server_broken_says_so(server):  # noqa: F811
    note = prepare(server)
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)

    def broken(h):
        h.images[OLD] = (*h.images[OLD][:2], False, None)
    server.fail["podman-compose"] = broken
    ask(server, "upgrade", note["offer"])
    turns(server, 1)
    assert last(server) == ("needs_person", "failed")
    turns(server, 2)
    assert [r["result"] for r in records(server)] == ["needs_person"] and said(server)["helper"]["person"]


def test_an_upgrade_that_fails_before_the_switch_is_not_done(server):  # noqa: F811
    note = prepare(server)
    server.fail["recover /data/auth.db"] = lambda h: (1, "Refused: x.")
    ask(server, "upgrade", note["offer"])
    turns(server, 1)
    assert last(server) == ("not_done", "failed") and image_in_use(server) == OLD


def test_an_upgrade_that_needs_the_snapshot_to_go_back(server):  # noqa: F811
    note = prepare(server)
    server.images[BUILT], server.refuses = (*server.images[BUILT][:2], False, None), True
    ask(server, "upgrade", note["offer"])
    turns(server, 1)
    assert last(server) == ("went_back", "unhealthy") and image_in_use(server) == OLD and server.data == 1


def test_a_way_back_that_fails_is_not_an_upgrade_that_went_back(server):  # noqa: F811
    one = upgraded(server)
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server)[0] in ("not_done", "needs_person")


def test_a_backup_does_not_end_the_way_back(server):  # noqa: F811
    one = upgraded(server)
    ask(server, "backup", ident=TWO)
    turns(server, 1, one)
    assert last(server) == ("done", None) and state(server, "requests.json")["upgrade"]["id"] == ONE
    ask(server, "back", ONE, "3" * 32)
    turns(server, 1, one)
    assert last(server) == ("done", None) and image_in_use(server) == OLD
    assert state(server, "requests.json")["upgrade"] is None


def test_refusals_have_a_limit_on_every_day(server):  # noqa: F811
    one = turns(server, 1)
    for day in range(2):
        for n in range(sh.REFUSALS + 5):
            ask(server, "upgrade", TWO, f"{day}{n:031x}")
            turns(server, 1, one)
        assert log(server).count("refused") == sh.REFUSALS * (day + 1)
        server.clock += 86400


@pytest.mark.parametrize("action, note, runs, expected", [
    ("backup", {"by": ONE, "stage": "ended", "status": 0}, OLD, ("done", None)),
    ("backup", {"by": ONE, "stage": "ended", "status": 1}, OLD, ("not_done", "interrupted")),
    ("backup", {"by": ONE, "stage": "ended"}, OLD, ("not_done", "interrupted")),
    ("backup", {"by": None, "stage": "ended", "status": 0}, OLD, ("not_done", "interrupted")),
    ("backup", None, OLD, ("not_done", "interrupted")), ("backup", {}, OLD, ("needs_person", "interrupted")),
    ("upgrade", {"by": ONE, "stage": "ended", "status": 0}, NEW, ("done", None)),
    ("upgrade", {"by": ONE, "stage": "ended", "backup": "/b"}, OLD, ("went_back", "interrupted")),
    ("upgrade", {"by": ONE, "stage": "ended"}, OLD, ("not_done", "interrupted")),
    ("upgrade", {"by": None, "stage": "ended", "backup": "/b"}, OLD, ("not_done", "interrupted")),
    ("back", {"by": ONE, "stage": "ended", "backup": "/b"}, OLD, ("not_done", "interrupted")),
    ("back", {"by": ONE, "stage": "ended", "backup": "/b"}, NEW, ("not_done", "interrupted")),
    ("back", {"by": ONE, "stage": "ended", "backup": "/b", "status": 0, "action": "rollback"}, NEW, ("done", None)),
    ("upgrade", {"by": ONE, "stage": "ended", "backup": "/b", "status": 0, "action": "rollback"}, OLD,
     ("went_back", "interrupted")),
    ("upgrade", {"by": ONE, "stage": "person", "backup": "/b"}, OLD, ("needs_person", "interrupted")),
    ("upgrade", {"by": ONE, "stage": "switching", "backup": "/b"}, NEW, (None, None))])
def test_how_a_request_ended_that_was_cut_off(server, action, note, runs, expected):  # noqa: F811
    server.begin(runs, full=True)
    if note is not None:
        su.keep(notes(server) / su.JOURNAL, note)
    su.keep(notes(server) / sh.ASKED, {"handled": [ONE], "doing": {
        "id": ONE, "action": action, "target": "", "image_id": server.images[NEW][0], "from": server.images[OLD][0],
        "along": {}}})
    one = helper(server)
    got = one.resumed()
    assert got is (expected != (None, None)) and last(server) == expected
    one.told = ()
    one.serve(one.eyes.containers(), False)
    if got:  # it goes on at once
        assert said(server)["helper"]["last"]["result"] == expected[0]
    else:
        assert said(server)["helper"] is None and one.mem["doing"]


def test_two_records_that_wait_are_both_written_and_once(server):  # noqa: F811
    one, small = turns(server, 1), server.small
    server.small = lambda cmd, *a, **k: None if cmd[6] == sh.RECORD else small(cmd, *a, **k)
    for n in range(2):
        ask(server, "upgrade", TWO, f"{n:032x}")
        turns(server, 1, one)
    del server.small
    turns(server, 1, one)
    turns(server, 2)  # another start of the program
    assert [r["request"] for r in records(server)] == [f"{n:032x}" for n in range(2)]


def test_the_loop_looks_every_fifteen_seconds_and_ends_within_one(server, monkeypatch):  # noqa: F811
    one, slept, looks = helper(server), [], []

    def sleep(s):
        slept.append(s)
        if len(slept) == 20:
            one.end()
    monkeypatch.setattr(server, "sleep", sleep)
    monkeypatch.setattr(one, "turn", lambda: looks.append(len(slept)))
    assert one.run() == 0 and slept == [1] * 20 and looks == [0, 15]


# --------------------------------------------------------------------------------------- install, remove, status

def systemd(h, monkeypatch, answer=None):
    """What systemctl was told, and whether the unit was there then."""
    told, run, path = [], h.run, h.home() / ".config/systemd/user" / UNIT

    def ran(cmd, *a, **k):
        if cmd[0] == "systemctl":
            told.append((cmd[2], path.exists()))
            if answer:
                return answer(cmd)
        return run(cmd, *a, **k)
    monkeypatch.setattr(h, "run", ran)
    return told


def test_install_in_order_and_what_it_says(server, monkeypatch):  # noqa: F811
    path = server.home() / ".config/systemd/user" / UNIT
    path.unlink()
    notes(server).chmod(0o755)
    told = systemd(server, monkeypatch, lambda cmd: (0, "PATH=/usr/bin\n"))
    server.linger_on = False
    code, text = cli(server, "install")
    assert code == 0 and told == [("show-environment", False), ("daemon-reload", True), ("enable", True),
                                  ("restart", True)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o644 and stat.S_IMODE(notes(server).stat().st_mode) == 0o700
    assert f"Installed: {UNIT}. After a reboot it starts what runs now or later: api, core, edge, mqtt." in text
    assert "An admin can now ask for three things" in text and "cannot ask" not in text
    assert f"enable-linger {pwd.getpwuid(os.getuid()).pw_name}\n" in text
    turns(server, 1)
    assert said(server)["helper"]
    code, text = cli(server, "install", "--no-updates")
    assert "The dashboard cannot ask it for anything." in text and "An admin can now" not in text
    assert said(server)["helper"] is None
    for c in server.services.values():
        c["running"] = False
    assert "later: nothing yet, because the server is stopped." in cli(server, "install")[1]


@pytest.mark.parametrize("answer, says", [((1, "Failed to connect to bus\n"), "failed: Failed to connect to bus. Is"),
                                          (None, "failed. Is")])
def test_why_systemctl_failed(server, monkeypatch, answer, says):  # noqa: F811
    systemd(server, monkeypatch, lambda cmd: answer)
    code, text = cli(server, "install")
    assert code == 1 and "systemctl --user show-environment " + says in text
    assert cli(server, "status")[0] == 1


def test_remove_in_order_and_what_it_says(server, monkeypatch):  # noqa: F811
    told = systemd(server, monkeypatch, lambda cmd: (0, ""))
    code, text = cli(server, "remove")
    assert code == 0 and told == [("disable", True), ("daemon-reload", False)]
    assert f"are still in {notes(server)}" in text and "ATTENTION" not in text
    assert f"disable-linger {pwd.getpwuid(os.getuid()).pw_name}\n" in text


def test_remove_when_somebody_took_the_unit_away(server):  # noqa: F811
    (server.home() / ".config/systemd/user" / UNIT).unlink()
    assert cli(server, "remove")[0] == 0 and not state(server, "helper.json")


def test_remove_leaves_a_unit_that_is_not_its_own(server):  # noqa: F811
    path = server.home() / ".config/systemd/user" / UNIT
    path.write_text("[Unit]\n")
    code, text = cli(server, "remove")
    assert code == 1 and "was not written by this script" in text and path.exists() and state(server, "helper.json")


@pytest.mark.parametrize("more, says", [
    ({"backup": "/x/backups/b"}, r"did not end\. Go back first: python3 .*rollback "), ({}, r"did not end\.\n")])
def test_remove_names_an_upgrade_that_did_not_end(server, more, says):  # noqa: F811
    su.keep(notes(server) / su.JOURNAL, {"stage": "person"} | more)
    code, text = cli(server, "remove")
    assert code == 0 and re.search("ATTENTION: an upgrade or a way back " + says, text), text


def test_status_says_each_thing(server):  # noqa: F811
    code, text = cli(server, "status")
    assert code == 0 and re.search(r"helper: +runs\n", text) and re.search(r"without a sign-in: +yes\n", text)
    assert re.search(r"dashboard: +can ask for a backup", text)
    server.unit_runs = False
    code, text = cli(server, "status")
    assert code == 1 and f"does not run. Look at: systemctl --user status {UNIT}" in text
    cli(server, "install", "--no-updates")
    assert re.search(r"dashboard: +cannot ask", cli(server, "status")[1])


def test_run_without_an_install_says_what_to_do_and_the_mask_is_put_back(server):  # noqa: F811
    (notes(server) / "helper.json").unlink()
    before = os.umask(0o022)
    try:
        code, text = cli(server, "run")
        assert code == sh.NO_INSTALL and "server_helper.py install" in text
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


# --------------------------------------------------------------------------------------- the four rules, once more

def switching(h, **change):
    """The journal of an upgrade that was cut off with all of the new version's containers there."""
    halfway(h)
    if change:
        su.keep(notes(h) / su.JOURNAL, state(h, "upkeep.json") | change)


@pytest.mark.parametrize("whole", [True, False])
def test_the_end_of_an_upgrade_that_was_in_use(server, whole):  # noqa: F811
    """What is there is started; only what is missing needs compose."""
    switching(server)
    server.stored = 3
    if not whole:
        del server.services["edge"]
    server.power()
    made = server.made
    one = helper(server)
    assert one.settled() is True and server.made - made == (not whole)
    assert "Upgrade complete. The server runs signalweave:new. To go back: python3 scripts/server_upkeep.py rollback" \
        in log(server) and "after the new version had been in use" in log(server) and one.starting


def test_an_upgrade_that_was_in_use_is_said_to_be_done_only_when_that_is_on_the_disk(server, monkeypatch):  # noqa: F811
    switching(server)
    server.stored = 3
    server.power()
    keep = su.keep

    def full(path, what):
        if path.name == su.JOURNAL and what.get("stage") == "ended":
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    sync = su.sync_dir
    monkeypatch.setattr(su, "sync_dir", lambda d: full(Path(su.JOURNAL), {"stage": "ended"}) if sys._getframe(
        1).f_code.co_name == "save" else sync(d))
    one = helper(server)
    assert one.settled() is False and one.settled() is False
    assert "Upgrade complete" not in log(server) and "in order, but that could not be written" in log(server)
    assert image_in_use(server) == NEW and "Going back" not in log(server)  # it works, so it is not undone
    monkeypatch.undo()
    turns(server, 3, one)
    assert state(server, "upkeep.json")["stage"] == "ended" and image_in_use(server) == NEW and len(up(server)) == 4


def test_a_new_version_that_is_not_in_order_any_more_is_told(server):  # noqa: F811
    switching(server)
    server.stored = 3
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    server.power()
    turns(server, 4)
    assert "The new version is not in order: core or the dashboard did not get healthy" in log(server)
    assert image_in_use(server) == OLD


def careful(h, task, want=None):
    work = sh.Careful(h, sh.Log(h.tmp / "careful.log", h.now), project="signalweave", env_file=h.tmp / LOCK,
                      root=sh.ROOT)
    work.task, work.action, work.want = task, task, want
    return work


@pytest.mark.parametrize("task, gone, refused", [
    ("backup", {"edge"}, False), ("backup", {"core"}, True), ("upgrade", {"edge"}, True), ("back", {"edge"}, True)])
def test_what_is_missing_when_the_dashboard_asked(server, task, gone, refused):  # noqa: F811
    work = careful(server, task)
    exc = su.Missing(gone, [{"service": "mqtt"}, {"service": None}])
    if refused:
        with pytest.raises(su.Stop, match="lists no container"):
            work.missing(exc)
        assert work.cause == "missing"
    else:
        work.missing(exc)
        assert work.cause is None and work.known == {"mqtt"}


@pytest.mark.parametrize("task, there, refused", [
    ("backup", 7, False), ("backup", 8, True), ("upgrade", 7, False), ("upgrade", 8, True), ("back", 8, False)])
def test_the_number_of_backups_is_looked_at_under_the_lock_too(server, monkeypatch, task, there, refused):  # noqa: F811
    monkeypatch.setattr(sh, "backups_of", lambda *_: there)
    env = su.si.pairs((server.tmp / LOCK).read_text())
    work = careful(server, task, {"to": server.tmp, "along": su.along(su.ROOT, env), "from": server.images[OLD][0]})
    if refused:
        with pytest.raises(su.Stop, match="There are 8 backups"):
            work.an_install()
        assert work.cause == "full"
    else:
        work.an_install()


@pytest.mark.parametrize("change, taken", [
    ({}, True), ({"by": "person"}, False), ({"project": "other"}, False), ({"image_id": "x"}, False),
    ({"created": "20260105T235959Z"}, False), ({"created": "20260106T000001Z"}, True)])
def test_which_backup_an_upgrade_made(tmp_path, change, taken):
    made = tmp_path / "signalweave-20260106T000000Z"
    made.mkdir()
    (made / su.MANIFEST).write_text(json.dumps({"by": "helper", "project": "signalweave", "image_id": "old",
                                                "created": "20260106T000000Z"} | change))
    got = sh.backup_of(tmp_path, "signalweave", {"from": "old", "began": "20260106T000000Z"})
    assert got == (str(made) if taken else "")


def test_no_container_at_all_counts_after_ten_minutes(server):  # noqa: F811
    one = turns(server, 1)
    server.services.clear()
    server.clock = 5000
    one.look()
    for later, known in ((0, False), (599, False), (600, True)):
        server.clock = 5000 + later
        assert (one.look() == []) == known
    assert log(server).count("no container at all") == 1
    one.wanted, one.empty = set(), None
    assert one.look() == []


def test_a_loss_that_the_log_could_not_take_is_told_at_the_next_look(server):  # noqa: F811
    aside = server.tmp / "backups" / "signalweave-20260106T000000Z" / "replaced-1"
    aside.mkdir(parents=True)
    one = turns(server, 1)
    (aside / su.LOST).write_text("this was lost\n")
    turns(server, 2, one)
    assert "this was lost" not in log(server)  # it looks when it starts, and after a line that was not written
    one.log.failures += 1
    turns(server, 2, one)
    assert log(server).count("this was lost") == 1 and (aside / su.LOST_TOLD).exists()


def test_what_comes_late_is_started_too_but_not_at_each_look(server):  # noqa: F811
    server.power()
    late = server.services.pop("edge")
    one = turns(server, 45)
    assert not one.starting and "Without a container, so not started: edge" in log(server)
    server.services["edge"] = late
    server.fail["podman start"] = lambda h: (125, "")
    server.argv.clear()
    turns(server, 30, one)
    assert not [a for a in server.argv if a[1] == "start"]  # ten minutes after the last one ended
    server.fail.clear()
    turns(server, 16, one)
    assert len(up(server)) == 4 and one.wanted == {"mqtt", "core", "api", "edge"}


def test_what_was_stopped_while_the_machine_was_on_is_not_late(server):  # noqa: F811
    one = turns(server, 2)
    server.services["edge"]["running"] = False
    turns(server, 2, one)
    assert not one.starting and "edge" not in up(server)


@pytest.mark.parametrize("by, boot, person", [(None, "boot-1", True), ("start", "boot-1", False), (None, "x", False)])
def test_whose_an_unfinished_command_is(server, by, boot, person):  # noqa: F811
    note = {"stage": "switching", "by": by, "boot": boot}
    one = helper(server)
    assert one.left_to_a_person(note) == person and one.left_to_a_person(note | {"stage": "person"})


def test_what_is_stopped_meanwhile_is_taken_out_of_the_journal_first(server, monkeypatch):  # noqa: F811
    switching(server)
    one = turns(server, 2)
    server.services["edge"]["running"] = False
    close = sh.Helper.close
    monkeypatch.setattr(sh.Helper, "close", lambda *_: False)
    turns(server, 8, one)
    assert "edge" in one.wanted and "edge was stopped" not in log(server)
    monkeypatch.setattr(sh.Helper, "close", close)
    turns(server, 1, one)
    assert "edge" not in one.wanted and "edge was stopped" in log(server)
    assert state(server, "upkeep.json")["ran"] == ["api", "core", "mqtt"]


def stopped(h, **change):
    """A backup that was cut off while the server was stopped."""
    su.keep(notes(h) / su.JOURNAL, {"stage": "stopped", "by": None, "boot": "before", "action": "backup", "sick": [],
                                    "ran": ["api", "core", "edge", "mqtt"]} | change)
    h.power()


def test_a_server_that_does_not_get_healthy_after_a_backup_is_left_after_ten_minutes(server):  # noqa: F811
    stopped(server)
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    one = helper(server)
    one.settled()
    assert not one.starting or one.mending
    began, seen = one.began, []
    while state(server, "upkeep.json")["stage"] == "stopped":
        seen.append(one.settled())
        server.clock += 5
        assert server.clock < began + 700
    assert seen and all(s is False for s in seen) and server.clock - began == 605
    assert "It was started, but api and core and edge is not healthy" in log(server)
    note = state(server, "upkeep.json")
    assert note["stage"] == "person" and note["serve"] is True and note["decided"] == server.boot()
    assert "The server is started as it is" in log(server) and one.starting


def test_a_server_that_was_not_well_before_a_backup_only_has_to_run(server):  # noqa: F811
    stopped(server, sick=["api", "core", "edge", "mqtt"])
    server.images[OLD] = (*server.images[OLD][:2], False, None)
    turns(server, 4)
    assert state(server, "upkeep.json")["stage"] == "ended"


def test_the_end_of_what_a_backup_left_is_tried_until_it_is_written(server, monkeypatch):  # noqa: F811
    stopped(server)
    close, tries = sh.Helper.close, []
    monkeypatch.setattr(sh.Helper, "close", lambda *_: tries.append(1) and False)
    one = helper(server)
    assert [one.settled() for _ in range(4)] == [False] * 4 and len(tries) > 1 and one.mending
    monkeypatch.setattr(sh.Helper, "close", close)
    assert one.settled() is True and not one.mending


@pytest.mark.parametrize("breaks, serve", [
    (lambda h: None, True), (lambda h: h.services.pop("edge"), False),
    (lambda h: h.services["edge"].update(image=OLD), False), (lambda h: h.services.pop("api"), False)])
def test_what_is_started_while_a_person_is_awaited(server, breaks, serve):  # noqa: F811
    switching(server, along={}, ran=["api", "core", "edge", "mqtt"])
    breaks(server)
    server.power()
    turns(server, 8)
    note = state(server, "upkeep.json")
    assert (note["stage"], note["serve"]) == ("person", serve) and (len(up(server)) == 4) == serve, log(server)
    assert ("The server is started as it is" in log(server)) == serve
    assert log(server).count("a person has to end it") == 1


def test_it_is_decided_anew_at_each_start_of_the_machine(server):  # noqa: F811
    switching(server, along={})
    edge = server.services.pop("edge")
    edge["running"] = False
    server.power()
    one = turns(server, 8)
    assert not up(server)
    server.services["edge"] = edge
    turns(server, 8, one)
    assert not up(server)  # once at each start
    server.power()
    turns(server, 8)
    assert len(up(server)) == 4 and state(server, "upkeep.json")["stage"] == "person"


@pytest.mark.parametrize("newer, whole", [(None, True), (3, True), ("n", False)])
def test_what_an_older_journal_does_not_say_counts_as_in_use(server, newer, whole):  # noqa: F811
    switching(server)
    note = state(server, "upkeep.json") | {"newer": newer}
    if not whole:
        (Path(note["backup"]) / su.MANIFEST).unlink()
    server.argv.clear()
    assert helper(server).unused(note) is False and "stop" not in {a[1] for a in server.argv}


def test_a_server_that_cannot_be_stopped_for_the_look_counts_as_in_use(server):  # noqa: F811
    switching(server)
    server.fail["podman stop"] = lambda h: (125, "Error: no")
    one = helper(server)
    assert one.unused(state(server, "upkeep.json")) is False and "podman stop" in log(server)


@pytest.mark.parametrize("cause, says", [
    ("data", "it would put the data of the backup in the place"), ("broker_gone", "The way back needs a person.")])
def test_a_way_back_that_only_a_person_may_take(server, monkeypatch, cause, says):  # noqa: F811
    switching(server, back=True)
    server.power()

    def refuse(self, source):
        self.an_install()
        self.refuse(cause, "no")
    monkeypatch.setattr(sh.Mending, "rollback", refuse)
    one = helper(server)
    assert one.settled() is False
    assert says in log(server) and state(server, "upkeep.json")["stage"] == "person"


def test_a_way_back_that_had_ended_and_was_not_noted(server):  # noqa: F811
    """Begun by hand and not after an upgrade, so nothing is stopped to look whether the newer version was in use."""
    switching(server, action="rollback", newer=None)
    aside = Path(state(server, "upkeep.json")["backup"]) / "replaced-1"
    aside.mkdir()
    (aside / su.LOST).write_text("this was lost\n")
    server.begin(OLD, full=True)
    from test_server_helper import named
    named(server, OLD)
    one = helper(server)
    su.keep(notes(server) / su.JOURNAL, state(server, "upkeep.json") | {"boot": "before"})
    assert one.settled() is True
    note = state(server, "upkeep.json")
    assert (note["stage"], note["status"], note["action"]) == ("ended", 0, "rollback")
    assert "stop core" not in log(server)
    assert "this was lost" in log(server) and (aside / su.LOST_TOLD).exists()


def test_a_shutdown_in_a_way_back_is_none_of_its_tries(server, monkeypatch):  # noqa: F811
    switching(server, back=True)
    server.power()
    one = helper(server)

    def cut(*_, **__):
        one.stop = True
        return sh.Mending(server, one.log, project="signalweave", env_file=server.tmp / LOCK, root=sh.ROOT)
    monkeypatch.setattr(one, "upkeep", cut)
    monkeypatch.setattr(sh.Mending, "status", None, raising=False)
    assert one.settled() is False and state(server, "upkeep.json")["tries"] == 0


@pytest.mark.parametrize("action, shown", [("upgrade", "upgrade"), ("rm", None), (None, None)])
def test_which_command_is_open(server, action, shown):  # noqa: F811
    one = turns(server, 1)
    one.open = {"action": action}
    assert one.report(one.eyes.containers())["open"] == shown


def test_the_way_back_is_offered_for_seven_days_and_no_second_more(server):  # noqa: F811
    one = upgraded(server)
    until = one.way_back(one.eyes.containers())["until"]
    end = sh.datetime.strptime(until, sh.STAMP).replace(tzinfo=sh.timezone.utc)
    server.clock += (end - server.now()).total_seconds() - 1
    assert one.way_back(one.eyes.containers())
    server.clock += 1
    assert one.way_back(one.eyes.containers()) is None


def test_the_status_of_each_state(server):  # noqa: F811
    path = notes(server) / su.JOURNAL
    for note, says, code in ((None, "none yet", 0), ({"stage": "ended", "action": "backup"}, "backup, ended", 0),
                             ({"stage": "switching", "action": "upgrade", "backup": "/b"}, "NOT FINISHED, see", 1)):
        if note:
            su.keep(path, note)
        got, text = cli(server, "status")
        assert got == code and says in text and ("to go back" in text) == bool(code), text
    with sh.si.alone(server.tmp / LOCK):
        got, text = cli(server, "status")
    assert got == 0 and "upgrade, runs now" in text and "to go back" not in text


def test_what_ran_is_noted_although_podman_says_nothing(server):  # noqa: F811
    stopped(server)
    su.keep(notes(server) / su.RUNNING, state(server, "running.json") | {"wanted": ["core"]})
    server.fail["podman ps"] = lambda h: (125, "Error: no")
    turns(server, 1)
    assert state(server, "running.json")["wanted"] == ["api", "core", "edge", "mqtt"]


@pytest.mark.parametrize("starting", [False, True])
def test_a_minute_that_a_command_or_a_start_interrupts_begins_anew(server, monkeypatch, starting):  # noqa: F811
    one = turns(server, 1)
    server.services["edge"]["running"] = False
    turns(server, 3, one)
    if starting:
        one.starting = True
        monkeypatch.setattr(one, "start", lambda found: None)
    else:
        monkeypatch.setattr(one, "is_settled", lambda: False)
        monkeypatch.setattr(one, "settled", lambda: False)
    turns(server, 8, one)
    monkeypatch.undo()
    one.starting = False
    turns(server, 4, one)
    assert "edge" in one.wanted
    turns(server, 1, one)
    assert "edge" not in one.wanted


def test_the_moments_at_which_a_start_is_given_up_and_tried_again(server):  # noqa: F811
    server.power()
    edge = server.services.pop("edge")
    edge["running"] = False
    one = turns(server, 1)
    began = one.began
    turns(server, 39, one)
    assert one.starting and server.clock == began + 600
    turns(server, 1, one)
    assert not one.starting and one.again == began + 1200
    server.services["edge"] = edge
    server.clock = one.again
    turns(server, 1, one)
    assert one.starting


def test_a_circle_of_needs_ends_also_if_something_is_stopped(server):  # noqa: F811
    server.needs = {"core": ("api",), "api": ("core",)}
    one = turns(server, 1)
    server.services["edge"]["running"] = False
    turns(server, 6, one)
    server.power()
    one = turns(server, 3)
    assert up(server) == {"mqtt", "core", "api"} and not one.starting


def test_a_start_ends_although_something_needs_what_was_stopped(server):  # noqa: F811
    one = turns(server, 1)
    server.services["mqtt"]["running"] = False
    turns(server, 6, one)
    server.power()
    one = turns(server, 3)
    assert up(server) == {"edge"} and not one.starting


def test_the_answer_is_on_the_disk_when_there_is_room_again(server, monkeypatch):  # noqa: F811
    one, keep = turns(server, 1), su.keep
    ask(server, "backup")

    def full(path, what):
        if path.name == sh.ASKED and "last" in what:
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    turns(server, 1, one)
    assert last(server) == (None, None) and one.dirty
    monkeypatch.setattr(su, "keep", keep)
    server.small = lambda *_, **__: None  # and core does not answer
    turns(server, 1, one)
    assert last(server) == ("done", None)


def test_what_is_in_the_audit_log_does_not_wait_any_more(server):  # noqa: F811
    one = turns(server, 1)
    ask(server, "backup")
    turns(server, 3, one)
    assert len(records(server)) == 1 and state(server, "requests.json")["to_record"] == []


def test_a_loss_in_the_last_backup_is_shown_also_if_nothing_says_which_it_was(server):  # noqa: F811
    note = prepare(server)
    server.images[BUILT], server.refuses = (*server.images[BUILT][:2], False, None), True
    ask(server, "upgrade", note["offer"])
    one = turns(server, 1)
    assert state(server, "requests.json")["last"]["lost"] is True
    doing = {"id": ONE, "action": "upgrade", "from": server.images[OLD][0], "began": "20260106T000000Z"}
    one.finish(doing, "went_back", "interrupted")
    assert one.mem["last"]["lost"] is True
    one.finish(doing | {"action": "back"}, "done", None)
    assert one.mem["last"]["lost"] is False


def test_notes_of_the_helper_that_cannot_be_read(server):  # noqa: F811
    (notes(server) / su.HELPER).write_text("{")
    code, text = cli(server, "run")
    assert code == 1 and "helper.json cannot be read" in text
