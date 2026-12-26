"""scripts/server_helper.py and server_upkeep.py: what the helper does not know, what changes while it decides, and
what could not be written down (ADR-0043). Most of these did harm in a review. With the faked machine
of test_server_helper.py."""
import ast
import json
import os
import signal
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from test_server_helper import (  # noqa: E402, F401
    base,
    cli,
    halfway,
    helper,
    log,
    named,
    state,
    turns,
    up,
    upgrade,
)
from test_server_requests import (  # noqa: E402, F401 - some are fixtures
    BUILT,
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
ALL = {"mqtt", "core", "api", "edge"}


def image_of(h):
    (image,) = {c["image"] for s, c in h.services.items() if s != "mqtt"}
    return image


class Killed(BaseException):
    """The helper is gone, and nothing of it runs any more."""


def notes(h):
    return h.home() / ".local/state/signalweave/signalweave"


def disk_full(monkeypatch, when=lambda path, what: True, unlink=False):
    keep, gone = su.keep, Path.unlink

    def write(path, what):
        if when(path, what):
            raise OSError(28, "No space left on device")
        keep(path, what)

    def remove(path, missing_ok=False):
        if unlink and path.name == su.JOURNAL:
            raise OSError(28, "No space left on device")
        gone(path, missing_ok)
    monkeypatch.setattr(su, "keep", write)
    monkeypatch.setattr(Path, "unlink", remove)
    return lambda: (monkeypatch.setattr(su, "keep", keep), monkeypatch.setattr(Path, "unlink", gone))


def ended(path, what):
    return what.get("stage") == "ended"


# ------------------------------------------------------------- a way back that the dashboard asked for and was cut off

@pytest.mark.parametrize("reboot", [False, True])
def test_a_way_back_that_is_cut_off_keeps_the_rules_of_the_dashboard(server, monkeypatch, reboot):  # noqa: F811
    one = upgraded(server)
    server.refuses, before = True, server.data
    ask(server, "back", ONE, TWO)

    def killed(h):
        raise Killed
    server.fail["recover"] = killed  # it looks whether the older version can use the data
    ended_ = su.Upkeep.ended
    monkeypatch.setattr(su.Upkeep, "over", lambda self, status: None)
    monkeypatch.setattr(su.Upkeep, "ended", lambda self, exc, restoring: (_ for _ in ()).throw(exc))
    monkeypatch.setattr(su.Upkeep, "start_again", lambda self, active: None)
    monkeypatch.setattr(su.Upkeep, "moved_on", lambda self, active: (_ for _ in ()).throw(Killed()))
    with pytest.raises(BaseException):  # noqa: B017 - the kill
        turns(server, 1, one)
    monkeypatch.undo()
    assert ended_ is su.Upkeep.ended and "api" not in up(server)
    server.fail.clear()
    if reboot:
        server.power()
    turns(server, 6)
    assert server.data == before and image_in_use(server) == BUILT and up(server) == ALL, log(server)
    assert last(server) == ("not_done", "interrupted")


# ------------------------------------------------------------- what changes while the helper decides

def test_what_a_person_does_meanwhile_is_not_undone(server, monkeypatch):  # noqa: F811
    """The journal is read under the lock, and the lock is held until what follows from it is done."""
    halfway(server)
    server.power()
    server.clock += 60
    alone, busy = sh.Helper.alone, []

    def slow(self):
        if not busy:  # at the terminal, just before the helper takes the lock
            busy.append(1)
            assert do(server, "rollback", backups(server)[0])[0] == 0
            server.clock += 60
            assert do(server, *upgrade(server))[0] == 0
        return alone(self)
    monkeypatch.setattr(sh.Helper, "alone", slow)
    turns(server, 6)
    assert busy and image_in_use(server) == NEW and state(server, "upkeep.json")["stage"] == "ended", log(server)


@pytest.mark.parametrize("what", ["way back", "request", "start"])
def test_nobody_can_begin_while_the_helper_works(server, monkeypatch, what):  # noqa: F811
    tried = []

    def person(h):
        try:
            with sh.si.alone(server.tmp / "signalweave.env"):
                tried.append("free")
        except sh.si.Busy:
            tried.append("busy")
    if what == "way back":
        halfway(server)
        server.power()
        keep = su.keep
        monkeypatch.setattr(su, "keep", lambda path, note: (person(server), keep(path, note))[1]
                            if path.name == su.JOURNAL else keep(path, note))
    elif what == "start":
        server.power()
        server.fail["podman start"] = person
    else:
        ask(server, "backup")
        server.fail["podman stop"] = person
        offered = sh.Helper.offered
        monkeypatch.setattr(sh.Helper, "offered", lambda self, found: (self.held and person(server), offered(
            self, found))[1])
    turns(server, 3)
    assert len(tried) >= 1 and set(tried) == {"busy"}


# ------------------------------------------------------------- cut off again

@pytest.mark.parametrize("again", [1, 2, 3])
def test_a_helper_that_ends_again_before_the_start_still_starts_it(server, monkeypatch, again):  # noqa: F811
    server.services["core"]["running"] = server.services["api"]["running"] = False  # as in the middle of a backup
    su.keep(notes(server) / su.JOURNAL, {"stage": "stopped", "by": ONE, "boot": server.boot(), "ran": sorted(ALL)})
    for _ in range(again):
        def killed(h):
            raise Killed
        server.fail["podman start"] = killed
        with pytest.raises(Killed):
            turns(server, 2)
        server.clock += 90
    server.fail.clear()
    turns(server, 8)
    assert up(server) == ALL and helper(server).wanted == ALL
    assert state(server, "upkeep.json")["stage"] == "ended"


def test_what_ran_is_in_the_journal_too(server):  # noqa: F811
    server.power()
    su.keep(notes(server) / su.JOURNAL, {"stage": "stopped", "by": None, "boot": "before", "ran": sorted(ALL)})
    (notes(server) / "running.json").write_text("{")
    turns(server, 3)
    assert up(server) == ALL


def test_a_backup_that_cannot_start_the_server_again_leaves_that_to_the_helper(server):  # noqa: F811
    server.fail["podman start"] = lambda h: (125, "Error: no")
    ask(server, "backup")
    one = turns(server, 1)
    assert last(server) == ("needs_person", "failed") and "core" not in up(server)
    server.fail.clear()
    turns(server, 6, one)
    assert up(server) == ALL and state(server, "upkeep.json")["stage"] == "ended"


# ------------------------------------------------------------- what cannot be written

def test_an_upgrade_that_cannot_be_noted_does_not_say_that_it_is_done(server, monkeypatch):  # noqa: F811
    room = disk_full(monkeypatch, ended, unlink=True)
    code, text = do(server, *upgrade(server))
    assert code == 3 and "AFTER THE NEXT START OF THIS MACHINE the helper would go back to" in text
    assert "Upgrade complete" not in text and "server_helper.py install" in text
    room()
    assert cli(server, "install")[0] == 0  # what the text says
    server.power()
    turns(server, 4)
    assert image_in_use(server) == NEW and up(server) == ALL


def test_an_upgrade_of_the_dashboard_that_cannot_be_noted(server, monkeypatch):  # noqa: F811
    note = prepare(server)
    room = disk_full(monkeypatch, ended, unlink=True)
    ask(server, "upgrade", note["offer"])
    one = turns(server, 3)
    assert last(server) == ("needs_person", "unwritten") and image_in_use(server) == BUILT, log(server)
    assert said(server)["helper"]["person"] and said(server)["helper"]["back"] is None
    room()
    turns(server, 5, one)  # it goes on trying, and does not take its own upgrade for one that was cut off
    assert state(server, "upkeep.json")["stage"] == "ended" and not said(server)["helper"]["person"]
    server.power()
    turns(server, 4)
    assert image_in_use(server) == BUILT


def test_the_way_back_after_an_upgrade_whose_note_was_lost_has_the_right_backup(server, monkeypatch):  # noqa: F811
    room = disk_full(monkeypatch, ended)
    ask(server, "upgrade", prepare(server)["offer"])
    monkeypatch.setattr(sh.Helper, "finish", lambda *a, **k: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        turns(server, 1)
    monkeypatch.undo()
    room()
    one = turns(server, 2)
    assert last(server) == ("done", None)
    assert state(server, "requests.json")["upgrade"]["backup"] == str(backups(server)[0])
    server.clock += 3600
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server) == ("done", None) and image_in_use(server) == OLD


def test_a_way_back_without_its_backup_is_not_offered(server):  # noqa: F811
    one = upgraded(server)
    assert one.way_back(one.look())
    (backups(server)[0] / "backup.json").unlink()
    assert one.way_back(one.look()) is None


def test_a_journal_that_was_written_although_the_disk_said_no_is_ended_too(server, monkeypatch):  # noqa: F811
    """The new file was in its place already when the directory could not be written out. The command ended there and
    nothing was stopped, but the journal said for ever that somebody is at work, and the dashboard was refused."""
    def refused(path, real=su.sync_dir, times=[]):  # noqa: B006
        times += [path] if path.name == "signalweave" else []
        if path.name == "signalweave" and len(times) == 1:
            raise OSError(5, "Input/output error")
        real(path)
    monkeypatch.setattr(su, "sync_dir", refused)
    assert do(server, "backup", "--to", server.tmp / "backups")[0] == 1 and up(server) == ALL
    assert state(server, "upkeep.json")["stage"] == "ended"


# ------------------------------------------------------------- limits, and what the dashboard hears

def test_the_way_back_says_why_it_is_not_open_any_more(server):  # noqa: F811
    one = upgraded(server)
    turns(server, 1, one)
    assert said(server)["helper"]["back"]["why"] is None
    with open(server.tmp / "signalweave.env", "a") as f:
        f.write("SW_TIMEZONE=UTC\n")
    server.clock += 60
    turns(server, 1, one)
    assert said(server)["helper"]["back"]["why"] == "changed"
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server) == ("refused", "changed") and image_in_use(server) == BUILT


def test_the_way_back_to_a_version_that_is_gone_is_not_open(server):  # noqa: F811
    one = upgraded(server)
    del server.images[OLD]
    server.clock += 60
    turns(server, 1, one)
    assert said(server)["helper"]["back"]["why"] == "image_gone"


def test_what_is_stopped_or_full_is_said_before_somebody_asks(server):  # noqa: F811
    one = upgraded(server)
    server.services["edge"]["running"] = False
    server.clock += 60
    turns(server, 1, one)
    assert said(server)["helper"]["back"]["why"] == "stopped"


@pytest.mark.parametrize("why", ["stopped", "full"])
def test_a_prepared_version_says_so_too(server, monkeypatch, why):  # noqa: F811
    prepare(server)
    if why == "stopped":
        server.services["edge"]["running"] = False
    else:
        monkeypatch.setattr(sh, "MAX_BACKUPS", 0)
    turns(server, 1)
    assert said(server)["helper"]["offer"]["why"] == why


def test_a_helper_that_was_stopped_does_not_blame_the_new_version(server):  # noqa: F811
    offer = prepare(server)["offer"]
    one = helper(server)

    def told_to_stop(h):
        server.fail.clear()
        os.kill(os.getpid(), signal.SIGTERM)
    server.fail["podman-compose"] = told_to_stop
    ask(server, "upgrade", offer)
    one.turn()
    assert image_in_use(server) == OLD and last(server) == ("went_back", "interrupted"), log(server)
    server.fail.clear()
    turns(server, 2)
    assert records(server)[-1]["reason"] == "interrupted"


def flood(h, one, action, target, n):
    """So many requests, one at each look."""
    h.argv.clear()
    before = log(h).count("Asked for in the dashboard")
    for i in range(n):
        ask(h, action, target, f"{i + 100:032x}")
        turns(h, 1, one)
    return log(h).count("Asked for in the dashboard") - before


@pytest.mark.parametrize("why", ["full", "stopped", "space", "gone"])
def test_the_limits_hold_for_requests_that_are_refused_late_too(server, monkeypatch, why):  # noqa: F811
    """Whoever controls core's database could push all else out of the log, and keep podman busy."""
    action, target = "backup", ""
    if why == "full":
        monkeypatch.setattr(sh, "MAX_BACKUPS", 0)
    elif why == "space":
        server.room = 1
    else:
        action, target = "upgrade", prepare(server)["offer"]
        if why == "stopped":
            server.services["edge"]["running"] = False
        else:
            server.fail["image inspect"] = lambda h: (125, "no such image")
    one = helper(server)
    begun = flood(server, one, action, target, 60)
    assert begun <= sh.REFUSALS + 1
    assert log(server).count("refused") <= sh.REFUSALS
    assert last(server) == ("refused", "limit") and one.free_from("backup" if action == "backup" else "change")
    size = len(log(server))
    flood(server, one, action, target, 20)
    assert len(log(server)) == size
    server.clock += 86400
    monkeypatch.undo()
    server.fail.clear()
    server.room = 1 << 40
    server.services["edge"]["running"] = True
    ask(server, action, target, TWO)
    turns(server, 1, one)
    assert last(server) == ("done", None)  # nobody is locked out for good


def test_what_stopped_the_server_is_recorded_however_much_was_refused_before(server):  # noqa: F811
    one = upgraded(server)
    one.mem["refusals"] = [f"{server.now():%Y-%m-%d}", sh.REFUSALS]
    server.refuses = True
    ask(server, "back", ONE, TWO)
    turns(server, 2, one)
    assert last(server) == ("refused", "data") and records(server)[-1]["request"] == TWO
    assert f"back ({TWO}): refused, data" in log(server)


def test_a_result_is_in_the_audit_log_once(server):  # noqa: F811
    small, lost = type(server).small, []

    def answer_lost(cmd, said, *a, **k):
        got = small(server, cmd, said, *a, **k)
        if "server.result" in cmd[6] and len(lost) < 3:
            lost.append(1)
            return None
        return got
    server.small = answer_lost
    ask(server, "backup")
    turns(server, 8)
    assert len(lost) == 3 and [r["request"] for r in records(server)] == [ONE]


@pytest.mark.parametrize("key", ["server_request", "server_helper"])
def test_a_row_that_is_not_text_is_no_report_and_no_request(server, key):  # noqa: F811
    with closing(sqlite3.connect(server.volume / "core.db")) as db, db:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, CAST(x'ff41' AS TEXT))", (key,))
    got = said(server)
    assert got["helper"] is None and got["request"] is None
    one = helper(server)
    one.turn()
    assert one.told and said(server)["runs"]


def test_a_request_is_too_old_for_the_helper_when_the_page_says_so(server):  # noqa: F811
    ask(server, "backup", asked=server.now() - timedelta(seconds=sh.OPEN_S))
    turns(server, 1)
    assert not last(server)[0] and said(server)["request"]["state"] == "expired"


def test_a_version_in_another_form_does_not_hide_the_helper(server):  # noqa: F811
    prepare(server)
    path = notes(server) / su.PREPARED
    path.write_text(json.dumps(json.loads(path.read_text()) | {"version": "1.0 <b>"}))
    turns(server, 1)
    assert said(server)["helper"]["offer"]["version"] == "unknown"


def test_a_container_that_answers_without_end_is_cut_off():
    host = sh.Host()
    assert host.small([sys.executable, "-c", "print('x' * 19_999)"], "") == "x" * 19_999 + "\n"
    assert host.small([sys.executable, "-c", "print('x' * 20_000)"], "") is None


# ------------------------------------------------------------- what podman does not say

def test_an_empty_list_of_podman_is_not_a_server_without_containers(server):  # noqa: F811
    server.power()
    empty = [3]

    def listing(h):
        empty[0] -= 1
        return (0, "") if empty[0] >= 0 else None
    server.fail["podman ps"] = listing
    turns(server, 5)
    assert up(server) == ALL and "It is asked again" in log(server)


def test_an_empty_list_later_is_nobody_who_stopped_anything(server):  # noqa: F811
    one = turns(server, 1)
    server.fail["podman ps"] = lambda h: (0, "[]")
    turns(server, 10, one)
    server.fail.clear()
    server.power()
    turns(server, 3)
    assert up(server) == ALL


def test_what_podman_does_not_say_of_a_container_is_not_that_it_needs_nothing(server):  # noqa: F811
    one = turns(server, 1)
    server.services["mqtt"]["running"] = False
    turns(server, 6, one)
    server.power()
    server.fail[".Dependencies"] = lambda h: (125, "Error: no")
    one = turns(server, 6)
    assert not up(server) and "podman does not say what core needs, so it is not started yet" in log(server)
    server.fail.clear()
    turns(server, 4, one)
    assert up(server) == {"edge"} and "core is not started: it needs mqtt, which was stopped" in log(server)


def test_notes_that_cannot_be_read_are_not_taken_for_none(server):  # noqa: F811
    turns(server, 1)
    (notes(server) / "requests.json").write_text("{")
    ask(server, "backup")
    turns(server, 2)
    assert last(server) == ("refused", "limit") and "requests.json cannot be read" in log(server)
    server.power()
    (notes(server) / "running.json").write_text("{")
    turns(server, 2)
    assert not up(server) and "it is not known what ran before" in log(server)
    (notes(server) / "helper.json").write_text(json.dumps([]))
    assert cli(server, "run")[0] == 1  # and not NO_INSTALL, after which systemd would not try again


# ------------------------------------------------------- the four rules, with what broke each of them in a review

def cut(h, word, act):
    """The process of `act` is gone when it runs the command with `word` in it. What podman did until then is for the
    caller to say."""
    h.fail[word] = lambda h: os._exit(9)
    pid = os.fork()
    if not pid:
        act(h)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    h.fail.clear()


@pytest.mark.parametrize("asker", ["dashboard", "terminal"])
@pytest.mark.parametrize("made", ["mqtt core", "core", "mqtt", "mqtt core api", ""])
def test_the_edge_comes_back_after_a_cut_while_compose_makes_the_containers(server, asker, made):  # noqa: F811
    """M1: with no container of the edge there, the way back took this for a server without one, and was "complete"."""
    if asker == "dashboard":
        ask(server, "upgrade", prepare(server)["offer"])
        cut(server, "podman-compose", lambda h: turns(h, 1))
    else:
        cut(server, "podman-compose", lambda h: do(h, *upgrade(h)))
    server.begin(BUILT if asker == "dashboard" else NEW, full=True)
    server.services = {s: server.services[s] for s in made.split()}
    server.power()
    turns(server, 60)
    assert up(server) == ALL and image_in_use(server) == OLD, log(server)
    assert state(server, "upkeep.json")["stage"] == "ended"
    assert asker == "terminal" or last(server) == ("went_back", "interrupted")
    server.power()
    turns(server)
    assert up(server) == ALL


@pytest.mark.parametrize("gone", [False, True])
def test_the_edge_that_was_not_started_yet_is_not_forgotten(server, gone):  # noqa: F811
    """Only the helper was killed, at the end of the way back: all but the edge ran the older version, so there was
    nothing to go back to, three times, and then it was left to a person."""
    ask(server, "upgrade", prepare(server)["offer"])
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)
    cut(server, "logs", lambda h: turns(h, 1))
    server.begin(OLD, full=True)
    su.si.init_secrets.replace(server.tmp / "signalweave.env", (server.tmp / "signalweave.env").read_text().replace(
        BUILT, OLD).encode(), 0o600)
    server.services["edge"]["running"] = False
    if gone:
        del server.services["edge"]
    turns(server, 4)
    assert up(server) == ALL and state(server, "upkeep.json")["stage"] == "ended", log(server)
    assert last(server) == ("went_back", "interrupted") and image_in_use(server) == OLD


@pytest.mark.parametrize("asker", ["dashboard", "terminal"])
@pytest.mark.parametrize("empty", [(1, 9), (2, 1)])
def test_an_empty_list_in_a_backup_does_not_leave_the_server_stopped(server, monkeypatch, asker, empty):  # noqa: F811
    """M2: core and the dashboard "were not running before, and are left stopped", and that was "done"."""
    active, asked = su.Upkeep.active, []

    def nothing(h):
        asked.append(1)
        return (0, "[]") if empty[0] <= len(asked) < sum(empty) else None

    def blind(self):
        server.fail["podman ps"] = nothing
        try:
            return active(self)
        finally:
            server.fail.clear()
    monkeypatch.setattr(su.Upkeep, "active", blind)
    if asker == "dashboard":
        ask(server, "backup")
        turns(server, 8)
        assert last(server)[0] in ("done", "not_done")
    else:
        code, text = do(server, "backup", "--to", server.tmp / "backups")
        assert code in (0, 1) and "NEEDS ATTENTION" not in text
    assert asked and up(server) == ALL, log(server)
    server.power()
    turns(server, 8)
    assert up(server) == ALL and state(server, "upkeep.json").get("stage") in (None, "ended")


OFF = {"a minute": 60, "two hours": 7200, "weeks": 21 * 86400}
# what the real podman-compose leaves, one after the other: the broker, then the edge, core and the dashboard are made
LEFT = ["", "mqtt", "mqtt edge", "mqtt edge core", "mqtt edge core api"]


@pytest.mark.parametrize("off", OFF)
@pytest.mark.parametrize("skew", [0, -1800, 7200])
@pytest.mark.parametrize("left", LEFT)
def test_the_way_back_does_not_ask_how_long_the_power_was_off(server, off, skew, left):  # noqa: F811
    """After an hour, or with a wrong clock at the start, nothing was done and the server stayed down."""
    halfway(server)
    server.services = {s: server.services[s] for s in left.split()}
    server.skew = skew
    server.power(OFF[off])
    turns(server, 60)
    assert up(server) == ALL and image_in_use(server) == OLD and server.data == 0, log(server)
    assert state(server, "upkeep.json")["stage"] == "ended"


@pytest.mark.parametrize("off", OFF)
@pytest.mark.parametrize("asker", ["dashboard", "terminal"])
@pytest.mark.parametrize("left", ["mqtt edge core", "mqtt edge core api"])
def test_what_decides_is_whether_the_new_version_stored_anything(server, off, asker, left):  # noqa: F811
    """Rule 3. Then what is there is of the new version, which runs again, and its data is not touched. If it stored
    nothing, the snapshot takes its place if the older version needs that, and what it does not have is told."""
    new = BUILT if asker == "dashboard" else NEW
    for stored in (3, 0):
        server.begin(OLD, full=True)
        named(server, OLD)
        server.stored = server.data = 0
        server.clock += 90000
        if asker == "dashboard":
            ask(server, "upgrade", prepare(server)["offer"], ident=str(stored) * 32)
            cut(server, "build_info", lambda h: turns(h, 1))
        else:
            cut(server, "build_info", lambda h: do(h, *upgrade(h)))
        server.begin(new, full=True)
        server.services = {s: server.services[s] for s in left.split()}
        server.stored, server.refuses = stored, True
        server.power(OFF[off])
        start = len(log(server))
        turns(server, 30)
        said = log(server)[start:]
        assert up(server) == ALL and image_in_use(server) == (new if stored else OLD), said
        assert server.data == (0 if stored else 1) and ("(repeat them now)" in said) == (not stored), said
        assert state(server, "upkeep.json")["stage"] == "ended" and cli(server, "status")[0] == 0
        assert asker == "terminal" or last(server) == (("done", None) if stored else ("went_back", "interrupted"))


@pytest.mark.parametrize("refuses", [False, True])
def test_a_new_version_that_was_in_use_and_does_not_work_any_more(server, refuses):  # noqa: F811
    """The older one, if it accepts the data as it is. Else a person decides, and what is there runs meanwhile."""
    halfway(server)
    server.stored, server.refuses = 3, refuses
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    server.power(86400)
    turns(server, 30)
    assert server.data == 0 and up(server) == ALL, log(server)
    assert image_of(server) == (NEW if refuses else OLD)
    assert state(server, "upkeep.json")["stage"] == ("person" if refuses else "ended")
    assert cli(server, "status")[0] == (1 if refuses else 0)
    assert ("server_upkeep.py rollback" in log(server)) or not refuses


def test_what_a_check_cannot_say_counts_as_in_use(server):  # noqa: F811
    halfway(server)
    server.refuses = True
    server.fail["recover /data/core.db /backup/core.db"] = lambda h: (1, "Snapshot failed (OSError)")
    server.power()
    turns(server, 8)
    assert server.data == 0 and image_in_use(server) == NEW and up(server) == ALL


def test_a_way_back_that_a_person_began_is_not_older_than_it_is(server):  # noqa: F811
    """It took over the time of the upgrade that was killed two days before, and that was too long ago."""
    halfway(server)
    server.clock += 2 * 86400
    server.stored = 9
    cut(server, "podman-compose", lambda h: do(h, "rollback", backups(h)[0]))
    server.services = {"mqtt": server.services["mqtt"]}
    server.power(120)
    turns(server, 30)
    assert image_in_use(server) == OLD and up(server) == ALL and server.data == 0, log(server)


def test_an_upgrade_killed_at_the_terminal_is_for_a_person_until_the_next_start(server):  # noqa: F811
    halfway(server)
    server.stored = 3
    turns(server, 8)
    code, text = cli(server, "status")
    assert code == 1 and "server_upkeep.py rollback" in text and "server_helper.py install" in text
    assert "server_upkeep.py rollback" in log(server) and image_in_use(server) == NEW
    assert cli(server, "install")[0] == 0 and cli(server, "status")[0] == 0


@pytest.mark.parametrize("what", ["rollback", "backup"])
def test_nothing_at_the_terminal_is_complete_if_its_end_could_not_be_noted(server, monkeypatch, what):  # noqa: F811
    """M4: "Rollback complete", exit status 0, and the server was down after the next start of the machine."""
    assert do(server, *upgrade(server))[0] == 0
    server.clock += 5
    room = disk_full(monkeypatch, ended, unlink=True)
    code, text = do(server, *(("rollback", backups(server)[0]) if what == "rollback" else (
        "backup", "--to", server.tmp / "backups")))
    assert code == 3 and "NEEDS ATTENTION" in text and "server_helper.py install" in text
    assert f"{what.capitalize()} complete" not in text and up(server) == ALL
    room()
    monkeypatch.setattr(su, "GOES_ALONG", (*su.GOES_ALONG, "README.md"))  # the folder of the older version
    server.power()
    turns(server, 8)
    assert up(server) == ALL and image_in_use(server) == (OLD if what == "rollback" else NEW), log(server)


@pytest.mark.parametrize("ender", ["helper", "rollback", "install"])
def test_what_was_lost_is_told_also_if_the_way_back_was_cut_off_after_it(server, ender):  # noqa: F811
    """M5: the second try found the data usable and said that every event is still there. Nobody heard which deletions
    and which consent had to be repeated."""
    halfway(server)
    server.refuses = True
    server.power()
    cut(server, su.STEPS_LOST, lambda h: turns(h, 1))
    server.data, server.refuses, server.text = 1, False, ""
    for s in su.USING:
        server.services[s]["running"] = False
    server.power(60)
    start = len(log(server))
    if ender == "helper":
        turns(server, 8)
        said = log(server)[start:]
    elif ender == "rollback":
        code, said = do(server, "rollback", backups(server)[0])
        assert code == 0, said
    else:
        server.begin(OLD, full=True)
        su.si.init_secrets.replace(server.tmp / "signalweave.env", (server.tmp / "signalweave.env").read_text().replace(
            NEW, OLD).encode(), 0o600)
        code, said = cli(server, "install")
        assert code == 0, said
    assert image_in_use(server) == OLD and up(server) == ALL
    assert "(repeat them now)" in said and "The accounts are those of the snapshot" in said, said
    (gone,) = [p for p in backups(server)[0].glob("replaced-*") if (p / su.LOST_TOLD).exists()]
    assert str(gone) in said
    again = len(log(server))
    turns(server, 2)
    assert "repeat them now" not in log(server)[again:]


# ------------------------------------------------------------------------------- the minor ones of that review

def test_an_end_that_was_written_late_does_not_cover_a_newer_command(server, monkeypatch):  # noqa: F811
    """m1: the helper wrote its old "ended" over the "switching" of a rollback that was killed at the terminal."""
    ask(server, "upgrade", prepare(server)["offer"])
    room = disk_full(monkeypatch, ended, unlink=True)
    one = turns(server, 1)
    assert one.unsaved
    room()
    server.clock += 60
    cut(server, "podman-compose", lambda h: do(h, "rollback", backups(h)[0]))
    note = state(server, "upkeep.json")
    turns(server, 1, one)
    now = state(server, "upkeep.json")
    assert now["stage"] == note["stage"] == "switching" and now["action"] == "rollback" and not one.unsaved


def test_a_person_who_ends_it_meanwhile_does_not_confuse_the_next_start(server):  # noqa: F811
    """m2: "a start is going on" stayed, so the next stopped server was taken for started, without a start."""
    failed = {"podman start": lambda h: (125, "Error: no")}
    server.fail.update(failed)
    ask(server, "backup")
    one = turns(server, 3)
    assert one.mending and not server.services["core"]["running"]
    server.fail.clear()
    server.begin(OLD, full=True)
    assert cli(server, "install")[0] == 0
    server.clock += 90000
    turns(server, 1, one)
    assert not one.mending
    server.fail.update(failed)
    ask(server, "backup", ident=TWO)
    turns(server, 2, one)
    server.fail.clear()
    turns(server, 60, one)
    assert up(server) == ALL and state(server, "upkeep.json")["stage"] == "ended", log(server)


def test_a_power_cut_is_not_a_failed_try(server):  # noqa: F811
    """m3: after three cuts during the way back a server in order was left down until somebody came."""
    halfway(server)
    for _ in range(sh.TRIES + 2):
        server.power(60)
        cut(server, "podman-compose", lambda h: turns(h, 1))
    server.power(60)
    turns(server, 4)
    assert image_in_use(server) == OLD and up(server) == ALL, log(server)


@pytest.mark.parametrize("answer", ["warning", "nonsense"])
def test_an_answer_of_podman_that_cannot_be_used_is_in_the_log(server, answer):  # noqa: F811
    """m4: 600 looks started nothing, and the log ended at "What ran before". A warning before the list is no reason."""
    run = server.run

    def with_a_warning(cmd, *args, **kw):
        got = run(cmd, *args, **kw)
        if cmd[:2] != ["podman", "ps"]:
            return got
        return 0, f'time="x" level=warning msg="[a]"\n{got[1]}' if answer == "warning" else "what?"
    server.run = with_a_warning
    server.power()
    turns(server, 5)
    assert (up(server) == ALL) == (answer == "warning")
    assert ("podman did not say which containers there are" in log(server)) == (answer == "nonsense")


def test_what_the_way_back_needs_is_on_the_disk_before_the_journal_names_it(server, monkeypatch):  # noqa: F811
    """m5: the directory of a backup in its parent, the settings file that is put back, and `replaced-*`."""
    done, real, keep = [], su.sync_dir, su.keep
    monkeypatch.setattr(su, "sync_dir", lambda path: (done.append(Path(path)), real(path)))
    monkeypatch.setattr(su, "keep", lambda path, what: (done.append(what.get("stage")), keep(path, what)))
    server.images[NEW] = (*server.images[NEW][:2], False, None)
    server.refuses = True
    assert do(server, *upgrade(server))[0] == 1
    (made,) = backups(server)
    first = done.index("switching")
    assert {made.parent, server.tmp, made} <= set(done[:first])
    assert made in done[first:done.index("ended")] and server.tmp in done[first:done.index("ended")]


def test_the_unit_promises_no_time_that_the_machine_does_not_give():
    """m6: at a shutdown the service manager of the account ends sooner than TimeoutStopSec."""
    assert "has less time than that; then the journal says how to go on" in " ".join(sh.unit.__doc__.split())


def test_each_rule_is_kept_in_one_place():
    """The docstring of `Upkeep` says so. Two reviews found the same kind of fault wherever a rule was kept twice."""
    calls, words = {}, {}
    for module in (su, sh):
        for f in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if not isinstance(f, ast.FunctionDef):
                continue
            for n in ast.walk(f):
                if isinstance(n, ast.Call):
                    name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                    calls.setdefault(name, set()).add(f.name)
                elif isinstance(n, ast.Constant) and n.value in ("ps", "ended"):
                    words.setdefault(n.value, set()).add(f.name)
    assert {"backup", "go_back", "over", "start_as_before"} <= calls["unseen"]  # 1
    assert words["ended"] == {"journal", "unfinished", "commit", "over", "start_as_before", "go_back", "install",
                              "status"}  # the last one only shows it
    assert words["ps"] == {"listing"}  # 2
    assert calls["unused_since"] == {"unused"} and calls["unused"] == {"go_back"}  # 3
    assert calls["note_lost"] == {"go_back"}  # 4
    assert calls["tell_lost"] == {"go_back", "rollback", "upgrade", "install", "tell_left"}
    for word in ("unseen", "commit", "listing", "Missing", "unused_since", "Mending.prepare", "note_lost", "tell_lost"):
        assert f"`{word}`" in su.Upkeep.__doc__, word


# ------------------------------------------------------------------------------- the fourth review

class Dead:
    """A terminal whose connection is gone."""

    def write(self, text):
        raise OSError(5, "Input/output error")


@pytest.mark.parametrize("log_too", [False, True])
def test_what_was_lost_is_not_told_to_a_terminal_that_is_gone(server, monkeypatch, log_too):  # noqa: F811
    """The list was marked as told, and nobody could read it anywhere."""
    assert do(server, *upgrade(server))[0] == 0
    server.clock += 5 * 86400
    server.refuses, real = True, getattr(su, "log_to", None)

    def refused(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su, "log_to", refused if log_too else real, raising=False)
    assert su.main(["rollback", str(backups(server)[0]), "--env-file", str(server.tmp / "signalweave.env")],
                   server, Dead()) == 0
    assert server.data == 1
    monkeypatch.setattr(su, "log_to", real)
    code, text = cli(server, "status")
    assert ("repeat them now" in log(server)) == (not log_too) and (code, "lost.txt" in text) == (
        (1, True) if log_too else (0, False))
    turns(server, 2)
    assert log(server).count("repeat them now") == 1 and cli(server, "status")[0] == 0


@pytest.mark.parametrize("at_once", [False, True])
def test_a_container_of_compose_run_is_not_the_service(server, at_once):  # noqa: F811
    """It has every label of core, and only another name (seen with podman-compose 1.6.0). Core "was stopped", so it and
    the dashboard stayed down after a reboot; or the container was started too, on the same database."""
    server.services["once"] = {"id": "core_tmp", "running": False, "image": OLD, "service": "core",
                               "name": "signalweave_core_tmp15206"}
    turns(server, 1 if at_once else 10)
    assert "was stopped" not in log(server)
    server.power()
    turns(server, 60)
    assert up(server) == ALL and not [a for a in server.argv if "core_tmp" in a], log(server)
    assert do(server, "backup", "--to", server.tmp / "backups")[0] == 0 and up(server) == ALL


def test_what_else_ran_runs_after_a_way_back(server):  # noqa: F811
    """Compose leaves it alone, and then it "was stopped"."""
    server.services["prometheus"] = {"id": "prometheus-1", "running": True, "image": "broker"}
    turns(server, 1)
    halfway(server)
    for _ in range(2):
        server.power()
        turns(server, 20)
        assert up(server) == ALL | {"prometheus"}, log(server)


def test_an_edge_that_was_taken_away_is_named_on_the_card(server):  # noqa: F811
    """It offered the switch, and each click was refused."""
    prepare(server)
    turns(server, 1)
    del server.services["edge"]
    one = turns(server, 5)
    assert said(server)["helper"]["offer"]["why"] == "missing"
    assert cli(server, "install")[0] == 0
    one = turns(server, 5)
    assert said(server)["helper"]["offer"]["why"] is None
    ask(server, "upgrade", state(server, "prepared.json")["offer"])
    turns(server, 1, one)
    assert last(server) == ("done", None)


def test_a_way_back_does_not_make_an_edge_that_was_taken_away(server):  # noqa: F811
    assert do(server, *upgrade(server))[0] == 0
    del server.services["edge"]
    assert cli(server, "install")[0] == 0
    server.clock += 60
    code, text = do(server, "rollback", backups(server)[0])
    assert code == 0 and "had an edge, which was taken away since" in text and up(server) == ALL - {"edge"}


@pytest.mark.parametrize("missing", ["edge", "mqtt", "core"])
def test_a_part_of_the_list_is_not_all_of_the_server(server, monkeypatch, missing):  # noqa: F811
    """What is there "was not whole", for good, though podman listed all of it a little later."""
    halfway(server)
    monkeypatch.setattr(su, "GOES_ALONG", (*su.GOES_ALONG, "README.md"))
    server.power()
    run, until = server.run, server.clock + 7200

    def part(cmd, *args, **kw):
        got = run(cmd, *args, **kw)
        if cmd[:2] == ["podman", "ps"] and server.clock < until:
            return 0, json.dumps([r for r in json.loads(got[1])
                                  if r["Labels"]["com.docker.compose.service"] != missing])
        return got
    server.run = part
    one = turns(server, 240)
    assert "It is asked again" in log(server) and log(server).count("It is asked again") < 4
    turns(server, 300, one)
    assert up(server) == ALL and image_of(server) == NEW, log(server)


def test_podman_that_does_not_answer_for_hours_does_not_end_in_giving_up(server):  # noqa: F811
    server.power()
    until = server.clock + 3 * 3600
    server.fail["podman ps"] = lambda h: (125, "Error: no") if h.clock < until else None
    turns(server, 800)
    assert up(server) == ALL and "Not started" not in log(server)


def test_what_is_stopped_while_a_command_is_unfinished_stays_stopped(server):  # noqa: F811
    halfway(server)
    server.stored = 3
    one = turns(server, 4)
    server.clock += 86400
    server.services["edge"]["running"] = False
    turns(server, 20, one)
    server.power()
    turns(server, 20)
    assert up(server) == ALL - {"edge"} and image_of(server) == NEW, log(server)


def test_an_upgrade_after_a_way_back_that_was_cut_off_tells_what_that_lost(server):  # noqa: F811
    halfway(server)
    server.refuses = True
    cut(server, su.STEPS_LOST, lambda h: do(h, "rollback", backups(h)[0]))
    server.data, server.refuses = 1, False
    server.begin(OLD, full=True)
    named(server, OLD)
    server.clock += 60
    code, text = do(server, *upgrade(server))
    assert code == 0 and "(repeat them now)" in text and "(repeat them now)" in log(server)
    assert not list(server.tmp.glob("backups/*/replaced-*/lost.txt"))
