"""What scripts/server_upkeep.py asks of podman and writes down for the helper (ADR-0043), one function at a time: what
the mutation check found untested. With the faked machine of test_server_helper.py."""
import io
import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
from test_server_helper import base, state  # noqa: E402, F401 - some are fixtures
from test_server_requests import data, server  # noqa: E402, F401
from test_server_upkeep import NEW, OLD, no_real_fsync, ready, su  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
FOUR = {"api", "core", "edge", "mqtt"}


def work_on(h, action="upgrade", out=None):
    work = su.Upkeep(h, out or io.StringIO(), project="signalweave", env_file=h.tmp / "signalweave.env", root=su.ROOT)
    work.action = action
    return work


def begun(h, **about):
    """As in the middle of a command, before its first note."""
    work = work_on(h)
    work.an_install()
    for k, v in about.items():
        setattr(work, k, v)
    return work


# ---------------------------------------------------------------------------------------- the log

def test_a_line_is_on_the_disk_when_it_counts_as_written(server, monkeypatch):  # noqa: F811
    path, seen, dirs = server.tmp / "x.log", [], []
    monkeypatch.setattr(su.os, "fsync", lambda fd: seen.append(Path(os.readlink(f"/proc/self/fd/{fd}")).read_text()))
    monkeypatch.setattr(su, "sync_dir", dirs.append)
    su.log_to(path, server.now(), "one\n\ntwo")
    at = "2026-01-06T00:00:00Z"
    assert seen == [f"{at} one\n{at} two\n"] and dirs == [path.parent]
    su.log_to(path, server.now(), "three")
    assert seen[1:] == [f"{at} one\n{at} two\n{at} three\n"] and dirs == [path.parent]


@pytest.mark.parametrize("more", [0, 1])
def test_the_log_begins_anew_when_it_is_larger_than_that(server, monkeypatch, more):  # noqa: F811
    path = server.tmp / "x.log"
    path.write_text("x" * (100 + more))
    monkeypatch.setattr(su, "LOG_BYTES", 100)
    su.log_to(path, server.now(), "one")
    assert (server.tmp / "x.log.1").exists() == bool(more) and path.read_text().startswith("x") == (not more)


# ---------------------------------------------------------------------------------------- what podman lists

def test_a_list_that_is_none_is_asked_for_three_times(server):  # noqa: F811
    work, said = work_on(server), []
    server.fail["podman ps"] = lambda h: said.append(h.clock) or (125, "Error: no")
    with pytest.raises(su.Stop, match="did not say which containers"):
        work.containers()
    assert said == [0, 2, 4] and server.clock == 4
    said.clear()
    server.fail["podman ps"] = lambda h: said.append(1) or ((0, "null") if len(said) > 1 else None)
    work.known = {"edge"}
    assert {c["service"] for c in work.containers()} == FOUR and len(said) == 1
    with pytest.raises(su.Missing) as got:
        work.containers()
    assert got.value.services == {"edge"} and got.value.rows == []


@pytest.mark.parametrize("gone", [{"core"}, {"api"}, {"core", "api"}])
def test_core_and_the_dashboard_are_asked_for_by_name_when_nothing_is_known(server, gone):  # noqa: F811
    """As after compose. Else the database could be opened while core runs."""
    server.fail["podman ps"] = lambda h: (0, json.dumps([row(f"signalweave_{s}_1", s) for s in FOUR - gone]))
    work = work_on(server)
    assert work.known == set()
    with pytest.raises(su.Missing) as got:
        work.containers()
    assert got.value.services == gone
    for s in gone:
        del server.services[s]
    assert {c["service"] for c in work.containers()} == FOUR - gone


@pytest.mark.parametrize("answer, there", [(None, True), ((0, ""), True), ((1, ""), False), ((125, "Error"), True)])
def test_only_a_clear_no_says_that_a_container_does_not_exist(server, monkeypatch, answer, there):  # noqa: F811
    asked = []
    monkeypatch.setattr(server, "run", lambda cmd, timeout=15, **kw: asked.append((cmd, timeout)) or answer)
    assert work_on(server).exists("core") == there
    assert asked == [(["podman", "container", "exists", "signalweave_core_1"], 60)]


def row(name, service="core"):
    return {"Id": "x", "Names": [name] if name else None, "State": "running",
            "Labels": {"com.docker.compose.service": service} if service else None}


@pytest.mark.parametrize("name, service, taken, once", [
    ("signalweave_core_1", "core", "core", False), ("signalweave-core-1", "core", "core", False),
    ("signalweave_core_tmp15206", "core", None, True), ("signalweave_core_1x", "core", None, True),
    ("signalweave_api_1", "core", None, True), (None, "core", "core", False), ("other", None, None, False)])
def test_whose_container_it_is(server, name, service, taken, once):  # noqa: F811
    (got,) = work_on(server).rows("a warning\n" + json.dumps([row(name, service)]))
    assert (got["service"], got["once"]) == (taken, once)


def test_what_is_no_list(server):  # noqa: F811
    rows = work_on(server).rows
    assert rows(None) is None and rows("Error: no") is None and rows('[{"Id": 1}, 3]') is None
    assert rows("[]") == rows("null") == rows("") == []


# ---------------------------------------------------------------------------------------- rule 1

@pytest.mark.parametrize("change, ident, sick, why", [
    (lambda h: None, None, set(), ""), (lambda h: None, OLD, set(), ""),
    (lambda h: h.services.clear(), None, set(), "podman lists no container"),
    (lambda h: h.services["edge"].update(running=False), None, set(), "^edge ran before"),
    (lambda h: h.services["edge"].update(running=False), None, {"edge"}, "^edge ran before"),
    (lambda h: h.services["edge"].update(image=NEW), None, set(), ""),
    (lambda h: h.services["edge"].update(image=NEW), OLD, set(), "do not all run that version"),
    (lambda h: h.images.update({OLD: ("1" * 64, None, False, None)}), None, set(), "^api and core and edge is not hea"),
    (lambda h: h.images.update({OLD: ("1" * 64, None, False, None)}), None, FOUR, ""),
    (lambda h: h.fail.update({"podman ps": lambda h: (125, "")}), None, set(), r"podman ps -a\)$")])
def test_why_a_server_does_not_run(server, change, ident, sick, why):  # noqa: F811
    change(server)
    got = work_on(server).unseen(FOUR, ident and server.images[ident][0], sick)
    assert got == "" if not why else su.re.search(why, got), got


def test_once_is_enough_if_nothing_else_is_said(server):  # noqa: F811
    server.services["edge"]["running"] = False
    assert work_on(server).unseen(FOUR) and server.clock == 0


def test_nothing_is_wanted_and_nothing_is_there(server):  # noqa: F811
    server.services.clear()
    assert work_on(server).unseen(set()) == ""


@pytest.mark.parametrize("seconds, after, looks", [(0, 1, 1), (4, 9, 3), (5, 9, 4), (4, 3, 3)])
def test_how_long_it_is_looked_at(server, monkeypatch, seconds, after, looks):  # noqa: F811
    work, seen = work_on(server), []
    server.clock = 100
    monkeypatch.setattr(work, "unseen_now", lambda *a: seen.append(server.clock) or ("no" if len(seen) < after else ""))
    assert work.unseen(FOUR, seconds=seconds) == ("" if after <= looks else "no")
    assert seen == [100 + 2 * n for n in range(looks)]


# ---------------------------------------------------------------------------------------- what is known before

def test_what_the_notes_say_ran_has_to_be_listed(server):  # noqa: F811
    notes = su.state_dir(server, "signalweave")
    del server.services["edge"]
    for action in ("rollback", "backup"):
        su.keep(notes / su.RUNNING, {"wanted": sorted(FOUR)})
        work = work_on(server, action)
        work.expect()
        assert work.ours == FOUR and work.known == FOUR - {"edge"}
        assert "ATTENTION: podman lists no container of edge" in work.out.getvalue()
    su.keep(notes / su.RUNNING, {})  # not known: what a command that was cut off noted still is
    su.keep(notes / su.JOURNAL, {"stage": "switching", "ran": ["mqtt", "edge"]})
    work = work_on(server, "rollback")
    work.expect()
    assert work.ours is None and "no container of edge" in work.out.getvalue()
    su.keep(notes / su.JOURNAL, {})
    del server.services["core"]
    su.keep(notes / su.RUNNING, {"wanted": sorted(FOUR)})
    for action in ("backup", "upgrade", "prepare"):
        with pytest.raises(su.Stop, match="server_helper.py install"):
            work_on(server, action).expect()
    work_on(server, "rollback").expect()


# ---------------------------------------------------------------------------------------- the journal

def test_what_a_step_takes_over_from_the_step_before(server):  # noqa: F811
    work = begun(server)
    work.begun("stopped")
    work.begun("switching", backup="b", own=True, newer="n")
    first = state(server, "upkeep.json")
    server.clock += 60
    work.begun("switching", backup="b", own=True)  # it says that already
    assert state(server, "upkeep.json") == first
    work.begun("switching", backup="b", replacing=True)
    got = state(server, "upkeep.json")
    assert (got["own"], got["newer"], got["replacing"], got["at"]) == (True, "n", True, "2026-01-06T00:01:00Z")
    left = got | {"tries": 2}
    for backup, own in (("b", True), ("c", None)):
        later = begun(server, left=left)
        later.begun("switching", backup=backup)
        got = state(server, "upkeep.json")
        assert (got.get("own"), got["tries"]) == (own, 2 if own else 0)
    ended = begun(server, left=left | {"stage": "ended"})
    ended.begun("switching", backup="b")
    assert "own" not in state(server, "upkeep.json")


def full(monkeypatch, *, removes=True):
    def no(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(su, "keep", no)
    if not removes:
        monkeypatch.setattr(su, "sync_dir", no)


def test_an_end_that_cannot_be_written_is_no_note_at_all(server, monkeypatch):  # noqa: F811
    work = begun(server)
    work.begun("switching", backup="b")
    path, synced = work.notes / su.JOURNAL, []
    full(monkeypatch)
    monkeypatch.setattr(su, "sync_dir", lambda d: synced.append((d, path.exists())))
    assert work.save({"stage": "person"}) is False and path.exists() and not synced
    assert work.save({"stage": "ended"}) is True and not path.exists() and synced == [(work.notes, False)]
    full(monkeypatch, removes=False)
    assert work.save({"stage": "ended"}) is False


def ending(server, monkeypatch, **about):  # noqa: F811
    work = begun(server, **about)
    work.begun("switching", backup="b")
    told = []
    monkeypatch.setattr(work, "lost_was_told", lambda: told.append(1))
    return work, told


def test_a_command_that_failed_and_left_all_in_order_has_ended(server, monkeypatch):  # noqa: F811
    work, told = ending(server, monkeypatch)
    assert work.over(1) == 1 and told and "ATTENTION" not in work.out.getvalue()
    assert (state(server, "upkeep.json")["stage"], state(server, "upkeep.json")["status"]) == ("ended", 1)


def test_a_command_that_failed_and_left_something_off_is_for_a_person(server, monkeypatch):  # noqa: F811
    work, told = ending(server, monkeypatch)
    server.services["edge"]["running"] = False
    began = server.clock
    assert work.over(1) == 3 and not told and server.clock - began == 10
    assert "THE SERVER NEEDS ATTENTION. It is not as it was: edge ran before" in work.out.getvalue()
    assert (state(server, "upkeep.json")["stage"], state(server, "upkeep.json")["status"]) == ("person", 3)


def test_a_command_that_failed_leaves_what_was_unfinished_before_it(server, monkeypatch):  # noqa: F811
    left = {"stage": "switching", "action": "upgrade", "backup": "z", "ran": sorted(FOUR)}
    work, told = ending(server, monkeypatch, left=left)
    assert work.over(1) == 1 and state(server, "upkeep.json") == left and not told


@pytest.mark.parametrize("status, says", [(1, True), (3, False)])
def test_how_it_ended_cannot_be_written(server, monkeypatch, status, says):  # noqa: F811
    work, told = ending(server, monkeypatch)
    full(monkeypatch, removes=False)
    assert work.over(status) == 3 and work.unsaved["status"] == status and not told
    assert ("could not be written" in work.out.getvalue()) == says


@pytest.mark.parametrize("signalled, stage", [(True, "switching"), (False, "stopped"), (False, "switching")])
def test_what_the_helper_can_mend_is_not_for_a_person(server, monkeypatch, signalled, stage):  # noqa: F811
    work = begun(server)
    work.begun(stage, backup="b")
    work.signals.came = signalled
    assert work.over(3) == 3
    assert state(server, "upkeep.json")["stage"] == (stage if signalled or stage == "stopped" else "person")


@pytest.mark.parametrize("status", [0, 1, 3])
def test_a_command_that_noted_nothing(server, monkeypatch, status):  # noqa: F811
    work, told = work_on(server), []
    monkeypatch.setattr(work, "lost_was_told", lambda: told.append(1))
    assert work.over(status) == status and bool(told) == (status == 1) and not state(server, "upkeep.json")


# ---------------------------------------------------------------------------------------- rules 3 and 4

def test_the_list_is_on_the_disk_with_its_name(server, monkeypatch):  # noqa: F811
    aside, synced = server.tmp / "b" / "replaced-1", []
    aside.mkdir(parents=True)
    monkeypatch.setattr(su, "sync_dir", synced.append)
    work_on(server).note_lost(aside, ["one", "two"])
    assert (aside / su.LOST).read_text() == "one\ntwo\n" and synced[-2:] == [aside, aside.parent]


@pytest.mark.parametrize("has_helper, unsaid, fails, told", [
    (False, 0, False, True), (False, 3, False, True), (False, 0, True, False), (True, 0, True, True)])
def test_when_a_list_counts_as_told(server, has_helper, unsaid, fails, told):  # noqa: F811
    class Out(io.StringIO):
        def write(self, text):
            if fails:
                raise OSError(5, "Input/output error")
            return super().write(text)
    aside = server.tmp / "b" / "replaced-1"
    aside.mkdir(parents=True)
    (aside / su.LOST).write_text("one\n")
    work = work_on(server, out=Out())
    work.unsaid = unsaid
    if not has_helper:
        (work.notes / su.HELPER).unlink()
    work.tell_lost(aside.parent)
    work.lost_was_told()
    assert (aside / su.LOST_TOLD).exists() == told and (aside / su.LOST).exists() == (not told)


class Log(io.StringIO):
    failures = 2

    def write(self, text):
        self.failures += self.bad
        return super().write(text)


@pytest.mark.parametrize("bad", [0, 1])
def test_the_log_of_the_helper_says_itself_if_it_failed(server, bad):  # noqa: F811
    aside = server.tmp / "b" / "replaced-1"
    aside.mkdir(parents=True)
    (aside / su.LOST).write_text("one\n")
    out = Log()
    out.bad = bad
    work = work_on(server, out=out)
    work.tell_lost(aside.parent)
    assert bool(work.lost) == (not bad)


@pytest.mark.parametrize("answer, unused", [
    ((0, "5 events, audit tail abc"), True), ((0, "6 events, audit tail abc"), False),
    ((0, "5 events, audit tail abd"), False), ((1, "INCOMPLETE"), False)])
def test_whether_anything_was_stored_since(server, answer, unused):  # noqa: F811
    target, seen = server.tmp / "b", []
    (target / ".sw-copy-used").mkdir(parents=True)
    (target / ".sw-copy-used" / "old").write_text("x")

    def recover(h):
        (work_dir,) = target.iterdir()
        seen.append((list(work_dir.iterdir()), work_dir.stat().st_mode & 0o777))
        return answer
    server.fail["recover"] = recover
    got = work_on(server).unused_since(target, {"events": 5, "audit_tail": "abc"}, NEW)
    assert got is unused and seen[0] == ([], 0o700) and not list(target.iterdir())
    assert work_on(server).unused_since(server.tmp / "gone", {"events": 5, "audit_tail": "abc"}, NEW) is False
