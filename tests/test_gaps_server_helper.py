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
