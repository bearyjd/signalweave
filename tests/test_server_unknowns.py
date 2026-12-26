"""scripts/server_helper.py and server_upkeep.py: what the helper does not know, what changes while it decides, and
what could not be written down (ADR-0043). Most of these did harm in a review. With the faked machine
of test_server_helper.py."""
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from test_server_helper import base, cli, halfway, helper, log, state, turns, up, upgrade  # noqa: E402, F401
from test_server_requests import (  # noqa: E402, F401 - some are fixtures
    BUILT,
    ONE,
    TWO,
    ask,
    data,
    last,
    prepare,
    said,
    server,
    upgraded,
)
from test_server_upkeep import NEW, OLD, backups, do, image_in_use, no_real_fsync, ready, su  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
ALL = {"mqtt", "core", "api", "edge"}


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
    monkeypatch.setattr(sh.Helper, "finish", lambda *a: (_ for _ in ()).throw(Killed()))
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
        times.append(path)
        if len(times) == 1:
            raise OSError(5, "Input/output error")
        real(path)
    monkeypatch.setattr(su, "sync_dir", refused)
    assert do(server, "backup", "--to", server.tmp / "backups")[0] == 1 and up(server) == ALL
    assert state(server, "upkeep.json")["stage"] == "ended"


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
