"""What the dashboard can ask of the helper on the server (ADR-0043): the requests in core's database, which an attacker
who controls that database can write too, and what the helper does with them. With the faked machine of
test_server_helper.py; the two scripts that it runs in core's container are the real ones."""
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from signalweave_core import CoreService, serverhelper  # noqa: E402
from signalweave_core.serverhelper import ServerHelper  # noqa: E402
from test_server_helper import (  # noqa: E402, F401 - two are fixtures
    base,
    cli,
    helper,
    log,
    machine,
    state,
    turns,
    up,
)
from test_server_upkeep import (  # noqa: E402, F401
    NEW,
    OLD,
    PW,
    backups,
    do,
    image_in_use,
    no_real_fsync,
    ready,
    su,
)

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
HEADER = {"x-signalweave": "1"}
BUILT = "signalweave:0.0.1-aaaaaaaaaaaa"  # what the fake builds from this source tree
ONE, TWO = "1" * 32, "2" * 32


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    path = tmp_path_factory.mktemp("data") / "core.db"
    CoreService(str(path)).close()
    return path


@pytest.fixture
def server(tmp_path, base, data):  # noqa: F811
    return installed(tmp_path / "server", base, data)


def installed(tmp, base, data, full=True):  # noqa: F811
    h = machine(tmp, base, full)
    shutil.copy(data, h.volume / "core.db")
    h.free_bytes = lambda path: h.__dict__.get("room", 1 << 40)
    code, text = cli(h, "install", "--updates", "--to", h.tmp / "backups")
    assert code == 0, text
    return h


def prepare(h):
    h.git["merge-base"] = ""
    code, text = do(h, "prepare")
    assert code == 0, text
    return state(h, "prepared.json")


def put(h, raw):
    with closing(sqlite3.connect(h.volume / "core.db")) as db, db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('server_request', ?)", (raw,))


def ask(h, action, target="", ident=ONE, asked=None, **more):
    put(h, json.dumps({"id": ident, "action": action, "target": target,
                       "asked": (asked or h.now()).strftime(sh.STAMP), "actor": "ann", **more}))


def said(h):
    """What the dashboard reads."""
    with closing(CoreService(str(h.volume / "core.db"))) as core:
        return ServerHelper(core).view(h.now())


def records(h, kind="server.result"):
    with closing(CoreService(str(h.volume / "core.db"))) as core:
        assert core.verify_audit()
        return [d for _, k, d in core.audit_log() if k == kind]


def last(h):
    got = state(h, "requests.json").get("last") or {}
    return got.get("result"), got.get("reason")


def verbs(h):
    return {" ".join(a[:2]) for a in h.argv if a[0] != "git"}


# --------------------------------------------------------------------------------------------- prepare

def test_prepare_builds_and_notes_and_leaves_the_server_as_it_is(server):
    before = (server.tmp / "signalweave.env").read_bytes()
    server.argv.clear()
    note = prepare(server)
    assert note["image"] == BUILT and note["image_id"] == "3" * 64 and note["from"] == "1" * 64
    assert image_in_use(server) == OLD and (server.tmp / "signalweave.env").read_bytes() == before
    assert not verbs(server) & {"podman stop", "podman start", "podman-compose --env-file"}
    assert set(note["along"]) == {"settings", *su.GOES_ALONG} and all(note["along"].values())
    assert prepare(server)["offer"] == note["offer"]  # the same again is the same
    turns(server, 1)
    assert said(server)["helper"]["offer"] == {"id": note["offer"], "version": "0.0.1-aaaaaaaaaaaa", "why": None}


def test_prepare_refuses_what_no_click_may_do(server):
    with open(server.tmp / "signalweave.env", "a") as f:
        f.write("SW_PULL=never\n")
    code, text = do(server, "prepare")
    assert code == 1 and "upgrade --bundle" in text and not state(server, "prepared.json")


def test_prepare_refuses_an_older_version(server):
    server.images[OLD] = ("1" * 64, "0.0.1-bbbbbbbbbbbb", True, None)
    run = server.run
    server.run = lambda cmd, *a, **k: (1, "") if "merge-base" in cmd else run(cmd, *a, **k)
    server.git["--is-shallow-repository"] = "false"
    code, text = do(server, "prepare")
    assert code == 1 and "is older than what runs" in text and not state(server, "prepared.json")


def test_prepare_of_what_runs_already_and_a_dry_run_note_nothing(server):
    code, text = do(server, "prepare", "--dry-run")
    assert code == 0 and "Dry run: nothing was changed" in text and not state(server, "prepared.json")
    server.images[BUILT] = ("1" * 64, "0.0.1-aaaaaaaaaaaa", True, None)
    code, text = do(server, "prepare")
    assert code == 0 and "already runs" in text and not state(server, "prepared.json")


def test_prepare_gets_the_broker_that_a_click_would_have_to_download(server, monkeypatch):
    got = []
    monkeypatch.setattr(su.si, "fetch_image", lambda host, engine, image, **k: got.append(image) or len(got) > 1)
    monkeypatch.setattr(su.Upkeep, "known_id", lambda self, name: "")
    code, text = do(server, "prepare")
    assert code == 1 and "could not be downloaded" in text and not state(server, "prepared.json")
    assert do(server, "prepare")[0] == 0 and got == [su.si.broker_pin(su.ROOT)[0]] * 2
    with open(server.tmp / "signalweave.env", "a") as f:
        f.write("SW_BROKER_IMAGE=broker\n")  # the settings name one that is here
    assert do(server, "prepare")[0] == 0 and len(got) == 2


def test_prepare_refuses_a_version_without_the_snapshot_tool(server, monkeypatch):
    probe = su.Upkeep.probe
    monkeypatch.setattr(su.Upkeep, "probe", lambda self, image, data=True: probe(self, image, data) | {
        "tool": image != BUILT})
    code, text = do(server, "prepare")
    assert code == 1 and "no version that can be prepared" in text and not state(server, "prepared.json")


def test_a_note_is_on_the_disk_with_its_name(tmp_path, monkeypatch):
    did = []
    monkeypatch.setattr(su, "sync_dir", lambda path: did.append((path, su.kept(tmp_path / "n"))))
    su.keep(tmp_path / "n", {"a": 1})
    assert did == [(tmp_path, {"a": 1})]


def test_prepare_without_a_helper_says_how_to_switch(tmp_path, base):  # noqa: F811
    h = machine(tmp_path / "s", base)
    code, text = do(h, "prepare")
    assert stat.S_IMODE((h.home() / ".local/state/signalweave/signalweave").stat().st_mode) == 0o700
    assert text.startswith("Preparing a version for the project signalweave:")
    assert code == 0 and f"upgrade --image {BUILT}" in text and "install --updates" in text


# --------------------------------------------------------------------------------------- the three requests

def test_an_upgrade_and_the_way_back(server):
    note = prepare(server)
    ask(server, "upgrade", note["offer"])
    one = turns(server, 2)
    assert image_in_use(server) == BUILT and last(server) == ("done", None), log(server)
    seen = said(server)["helper"]
    assert seen["offer"] is None and seen["back"]["id"] == ONE and seen["last"]["id"] == ONE and seen["backups"] == 1
    assert records(server) == [{"request": ONE, "action": "upgrade", "result": "done", "reason": None}]
    server.clock += 3600
    ask(server, "back", ONE, TWO)
    turns(server, 2, one)
    assert image_in_use(server) == OLD and last(server) == ("done", None), log(server)
    assert said(server)["helper"]["back"] is None
    assert said(server)["helper"]["offer"]["id"] == note["offer"]  # and forward again is possible
    assert len(backups(server)) == 1 and [r["action"] for r in records(server)] == ["upgrade", "back"]


def test_a_backup(server):
    ask(server, "backup")
    turns(server, 2)
    assert last(server) == ("done", None) and image_in_use(server) == OLD
    (made,) = backups(server)
    assert su.kept(made / "backup.json")["by"] == "helper"
    assert said(server)["helper"]["free_from"]["backup"] == (server.now() + timedelta(hours=12, seconds=-30)).strftime(
        sh.STAMP) or said(server)["helper"]["free_from"]["backup"]


def test_a_version_that_does_not_work_goes_back(server):
    note = prepare(server)
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)
    ask(server, "upgrade", note["offer"])
    turns(server, 2)
    assert image_in_use(server) == OLD and last(server) == ("went_back", "unhealthy")
    assert said(server)["helper"]["back"] is None


def test_a_version_that_does_not_work_goes_back_also_with_passwords_still_to_be_replaced(server):
    """Only a way back that was asked for in the dashboard is refused for them: here the server would stay down."""
    note = prepare(server)
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)
    server.fail["name='given_passwords'"] = lambda _: (0, "2\n")
    ask(server, "upgrade", note["offer"])
    turns(server, 2)
    assert image_in_use(server) == OLD and last(server) == ("went_back", "unhealthy")


def test_the_helper_without_updates_does_not_look_at_requests(server):
    assert cli(server, "install", "--no-updates")[0] == 0
    ask(server, "backup")
    server.argv.clear()
    turns(server, 5)
    assert not backups(server) and "podman exec" not in verbs(server)
    assert said(server)["helper"] is None  # and the dashboard knows at once
    assert cli(server, "install")[0] == 0 and state(server, "helper.json")["updates"] is False
    assert cli(server, "install", "--updates")[0] == 0 and cli(server, "install")[0] == 0
    assert state(server, "helper.json")["updates"] is True


def test_remove_takes_the_report_away(server):
    turns(server, 1)
    assert said(server)["helper"]
    assert cli(server, "remove")[0] == 0 and said(server)["helper"] is None


# ----------------------------------------------------------------------------- what an attacker writes there

GOOD = {"id": ONE, "action": "backup", "target": "", "asked": "2026-01-06T00:00:00Z"}
HOSTILE = [
    "", "null", "[]", "3", "{", "[" * 1900, "{\"a\":" * 390, "\x00", "9" * 1900, json.dumps([GOOD]), "nan", "{}",
    *(json.dumps(GOOD | change) for change in (
        {"id": ""}, {"id": ONE + "0"}, {"id": ONE.replace("1", "g")}, {"id": "../../../../etc/passwd"}, {"id": 1},
        {"id": None}, {"id": [ONE]}, {"id": ONE[:-1] + "\n"}, {"id": "\u0661" * 32}, {"action": "restore"},
        {"action": "rollback"}, {"action": "backup --to /"}, {"action": ["backup"]}, {"action": {"a": 1}},
        {"action": None}, {"action": ""}, {"target": "--image"}, {"target": "$(id)"}, {"target": "/x"},
        {"target": None}, {"target": 0}, {"target": "a" * 33}, {"asked": ""}, {"asked": 0}, {"asked": None},
        {"asked": "2026-01-05T23:49:00Z"}, {"asked": "2026-01-06T00:05:00Z"}, {"asked": "9999-99-99T00:00:00Z"},
        {"asked": "0001-01-01T00:00:00Z"}, {"asked": "2026-01-06T00:00:00Z\n"}, {"asked": "2026-01-06"})),
    json.dumps({k: v for k, v in GOOD.items() if k != "asked"}),
]


def test_a_request_that_is_not_in_order_is_nothing(server):
    now = datetime(2026, 1, 6, tzinfo=timezone.utc)
    assert sh.request_in(json.dumps(GOOD), now) == {k: GOOD[k] for k in ("id", "action", "target")}
    for raw in HOSTILE:
        assert sh.request_in(raw, now) is None, raw


@pytest.mark.parametrize("n", range(0, len(HOSTILE), 7))
def test_the_helper_goes_on_after_it(server, n):
    one = turns(server, 1)
    server.argv.clear()
    for raw in HOSTILE[n:n + 7]:
        put(server, raw)
        turns(server, 1, one)
    put(server, b"\xff\x00" * 4000)
    turns(server, 1, one)
    assert verbs(server) <= {"podman ps", "podman exec", "podman image"} and not backups(server)
    ask(server, "backup")
    turns(server, 1, one)
    assert len(backups(server)) == 1


def test_no_word_of_a_request_reaches_a_command_a_path_or_the_log(server):
    prepare(server)
    evil = "e41l" * 4
    server.argv.clear()
    for n, (action, target) in enumerate([("upgrade", "ab" * 16), ("back", "cd" * 16), ("backup", "ef" * 16)]):
        ask(server, action, target, f"{n:032x}", asked=None, actor=evil, image=evil, path="/" + evil, to=evil)
        turns(server, 1)
    turns(server, 1)
    shown = json.dumps([a for a in server.argv if a[1] != "exec"]) + log(server)
    assert evil not in shown and "ab" * 16 not in shown and "cd" * 16 not in shown and "ef" * 16 not in shown
    assert [r["result"] for r in records(server)] == ["refused", "refused", "done"]


@pytest.mark.parametrize("answer", [None, "", "x", "[]", "{}", "{" * 5000, '{"request": 7}', '{"request": {"id": 1}}'])
def test_what_comes_out_of_the_container_can_be_anything(server, answer):
    server.fail["small"] = lambda _: answer
    turns(server, 3)
    assert not backups(server) and up(server) == {"mqtt", "core", "api", "edge"}


def test_a_target_that_the_helper_does_not_know_is_refused(server):
    note = prepare(server)
    one = helper(server)
    for n, (action, target) in enumerate([("upgrade", ""), ("upgrade", TWO), ("upgrade", note["offer"][:-1]),
                                          ("back", ""), ("back", note["offer"]), ("back", TWO)]):
        ask(server, action, target, f"{n:032x}")
        turns(server, 1, one)
        assert last(server) == ("refused", "target")
    assert image_in_use(server) == OLD and server.started == 0 and not backups(server)


def test_the_same_request_is_done_once_also_when_an_old_copy_brings_it_back(server):
    ask(server, "backup")
    old = (server.volume / "core.db").read_bytes()
    one = turns(server, 3)
    assert len(backups(server)) == 1
    (server.volume / "core.db").write_bytes(old)
    server.clock += 1
    turns(server, 3, one)
    turns(server, 3)  # a new start of the helper remembers it as well
    assert len(backups(server)) == 1 and log(server).count("Asked for") == 1
    server.clock += 13 * 3600  # not even when the next backup is allowed
    turns(server, 3)
    assert len(backups(server)) == 1


def test_limits(server):
    note = prepare(server)
    one = helper(server)
    ask(server, "backup", ident="a" * 32)
    turns(server, 1, one)
    ask(server, "backup", ident="b" * 32)
    turns(server, 1, one)
    assert last(server) == ("refused", "limit") and len(backups(server)) == 1
    ask(server, "upgrade", note["offer"])  # another kind
    turns(server, 1, one)
    assert last(server) == ("done", None)
    ask(server, "back", ONE, "c" * 32)
    turns(server, 1, one)
    assert last(server) == ("refused", "limit") and image_in_use(server) == BUILT
    server.clock += 3600
    ask(server, "back", ONE, "d" * 32)
    turns(server, 1, one)
    assert image_in_use(server) == OLD
    server.clock += 12 * 3600
    ask(server, "backup", ident="e" * 32)
    turns(server, 1, one)
    assert len(backups(server)) == 3


def test_an_upgrade_that_fails_counts_for_the_limit_too(server):
    note = prepare(server)
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)
    one = helper(server)
    for n in range(5):
        ask(server, "upgrade", note["offer"], f"{n:032x}")
        turns(server, 1, one)
    assert last(server) == ("refused", "limit") and len(backups(server)) == 1


def test_a_clock_that_was_far_ahead_does_not_close_it_for_ever(server):
    server.clock += 400 * 86400
    ask(server, "backup")
    turns(server, 1)
    server.clock -= 400 * 86400
    one = turns(server, 1)
    assert last(server) == ("done", None)
    server.clock += 12 * 3600 + 60
    ask(server, "backup", ident=TWO)
    turns(server, 1, one)
    assert len(backups(server)) == 2


def test_somebody_has_to_clear_the_backups(server):
    one = helper(server)
    (server.tmp / "backups").mkdir()
    for n in range(sh.MAX_BACKUPS - 1):  # also what a cut-off run left counts: it has data in it
        (server.tmp / "backups" / f"signalweave-2025010{n + 1}T000000Z").mkdir()
    (server.tmp / "backups" / "signalweave-other-20260101T000000Z").mkdir()
    assert do(server, "backup", "--to", server.tmp / "backups")[0] == 0  # a person's own does not
    server.clock += 5
    ask(server, "backup")
    turns(server, 1, one)
    assert last(server) == ("done", None), log(server)
    server.clock += 13 * 3600
    note = prepare(server)
    for action, target, ident in (("backup", "", TWO), ("upgrade", note["offer"], "3" * 32)):
        ask(server, action, target, ident)
        turns(server, 1, one)
        assert last(server) == ("refused", "full") and image_in_use(server) == OLD
    assert said(server)["helper"]["backups"] == sh.MAX_BACKUPS


def test_a_disk_without_much_room_refuses(server):
    server.room = sh.FLOOR
    ask(server, "backup")
    one = turns(server, 1)
    assert last(server) == ("refused", "space") and not backups(server) and server.started == 0
    server.room = 1 << 40
    ask(server, "backup", ident=TWO)  # nothing was stopped, so it does not count for the limit
    turns(server, 1, one)
    assert last(server) == ("done", None)


@pytest.mark.parametrize("what, why", [("folder", "changed"), ("settings", "changed"), ("image", "image_gone"),
                                       ("retagged", "image_gone"), ("version", "other_version"), ("edge", "stopped"),
                                       ("broker", "broker_gone")])
@pytest.mark.parametrize("late", [False, True])  # also if it happens after the first look, under the command's own lock
def test_what_is_not_as_it_was_when_it_was_prepared(server, monkeypatch, what, why, late):
    note = prepare(server)
    images = dict(server.images)

    def change(_=None):
        if what == "folder":
            monkeypatch.setattr(su, "sha256", lambda path, real=su.sha256: "x" if path.name == "compose.secure.yml"
                                else real(path))
        elif what == "settings":
            with open(server.tmp / "signalweave.env", "a") as f:
                f.write("SW_API_BIND=0.0.0.0\n")
        elif what == "image":
            del server.images[BUILT]
        elif what == "retagged":
            server.images[BUILT] = ("7" * 64, "0.0.1-aaaaaaaaaaaa", True, None)
        elif what == "version":
            server.images["other"] = ("8" * 64, "9", True, None)
            for s in ("core", "api", "edge"):
                server.services[s]["image"] = "other"
        elif what == "edge":
            server.services["edge"]["running"] = False
        else:
            del server.images["broker"]
            server.images["other"] = images["broker"]
            server.services["mqtt"]["image"] = "other"
    if late:
        carry = sh.Helper.carry_out
        monkeypatch.setattr(sh.Helper, "carry_out", lambda self, doing: (change(), carry(self, doing))[1])
    else:
        change()
    before = {s: c["running"] for s, c in server.services.items()}
    ask(server, "upgrade", note["offer"])
    server.argv.clear()
    turns(server, 1)
    assert last(server) == ("refused", why), log(server)
    assert not verbs(server) & {"podman stop", "podman start", "podman-compose --env-file", "podman pull",
                                "podman build"}
    assert late or before == {s: c["running"] for s, c in server.services.items()}
    assert not state(server, "requests.json").get("began", {}).get("change") and not backups(server)


def test_what_a_careful_command_keeps_hides_nothing_of_the_command_itself():
    """`reason` was a method there, and the way back ended with a TypeError where it should have said why."""
    added = {n for n in vars(sh.Careful) if not n.startswith("__") and not callable(getattr(sh.Careful, n))}
    assert added and not {n for n in added if hasattr(su.Upkeep, n)}


def test_the_way_back_is_only_open_for_a_time_and_from_the_same_version(server):
    note = prepare(server)
    ask(server, "upgrade", note["offer"])
    one = turns(server, 1)
    server.clock += 7 * 86400
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server) == ("refused", "target") and image_in_use(server) == BUILT
    server.clock -= 86400
    server.clock -= 120
    server.images["other"] = ("8" * 64, "9", True, None)
    for s in ("core", "api", "edge"):
        server.services[s]["image"] = "other"
    ask(server, "back", ONE, "3" * 32)
    turns(server, 1, one)
    assert last(server) == ("refused", "target")


def upgraded(h):
    ask(h, "upgrade", prepare(h)["offer"])
    one = turns(h, 1)
    assert last(h) == ("done", None), log(h)
    h.clock += 3600
    return one


def test_the_way_back_never_puts_the_snapshot_in_the_place_of_the_data(server):
    """That would bring back what was deleted since, and undo withdrawn consent, at the word of whoever asks."""
    one = upgraded(server)
    server.refuses, data = True, server.data
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server) == ("refused", "data") and image_in_use(server) == BUILT and server.data == data
    server.refuses = False
    ask(server, "back", ONE, "3" * 32)  # it had stopped the server, so it counts
    turns(server, 1, one)
    assert last(server) == ("refused", "limit")


@pytest.mark.parametrize("answer", [(0, "2\n"), (1, "")])
@pytest.mark.parametrize("which", ["second_step", "limited", "given_passwords"])
def test_the_way_back_does_not_take_protection_away(server, which, answer):
    one = upgraded(server)
    server.fail[f"name='{which}'"] = lambda _: answer
    server.fail["name='second_step'"] = server.fail.get("name='second_step'", lambda _: (0, "0\n"))
    server.fail["name='limited'"] = server.fail.get("name='limited'", lambda _: (0, "0\n"))
    server.fail["name='given_passwords'"] = server.fail.get("name='given_passwords'", lambda _: (0, "0\n"))
    ask(server, "back", ONE, TWO)
    turns(server, 1, one)
    assert last(server) == ("refused", "data") and image_in_use(server) == BUILT


def test_a_way_back_from_the_dashboard_that_was_cut_off_keeps_the_rules_of_the_dashboard(server):
    """The helper is killed in the middle of it. What it does about it afterwards was still asked in the dashboard."""
    upgraded(server)
    ask(server, "back", ONE, TWO)
    pid = os.fork()
    if not pid:  # it is killed before it has written the version before into the settings
        su.Upkeep.set_image_back = lambda *_: os._exit(9)
        turns(server, 1)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    assert state(server, "upkeep.json")["stage"] == "switching"
    server.fail["name='given_passwords'"] = lambda _: (0, "2\n")
    turns(server, 8)
    assert state(server, "upkeep.json")["stage"] == "person" and "are protected" in log(server)


def test_after_an_upgrade_that_ended_badly_nothing_is_done(server):
    path = server.home() / ".local/state/signalweave/signalweave/upkeep.json"
    su.keep(path, {"stage": "person"})
    ask(server, "backup")
    turns(server, 1)
    assert last(server) == ("refused", "unfinished") and said(server)["helper"]["person"] and not backups(server)


def test_a_request_waits_while_somebody_works_at_the_terminal(server):
    one = turns(server, 1)
    ask(server, "backup")
    with sh.si.alone(server.tmp / "signalweave.env"):
        turns(server, 2, one)
        assert last(server) == (None, None)
    turns(server, 1, one)
    assert last(server) == ("done", None)


def test_nothing_is_done_that_cannot_be_written_down(server, monkeypatch):
    keep = su.keep

    def full(path, what):
        if path.name == sh.ASKED:
            raise OSError(28, "No space left on device")
        keep(path, what)
    monkeypatch.setattr(su, "keep", full)
    ask(server, "backup")
    one = turns(server, 2)
    assert not backups(server) and "nothing is done for the dashboard" in log(server)
    monkeypatch.setattr(su, "keep", keep)
    turns(server, 1, one)
    assert len(backups(server)) == 1


def test_refusals_do_not_fill_the_log(server):
    one = turns(server, 1)
    for n in range(sh.REFUSALS + 10):
        ask(server, "upgrade", TWO, f"{n:032x}")
        turns(server, 1, one)
    assert log(server).count("refused") == len(records(server)) == sh.REFUSALS
    server.clock += 86400
    ask(server, "upgrade", TWO, "f" * 32)
    turns(server, 1, one)
    assert log(server).count("refused") == sh.REFUSALS + 1
    assert len(state(server, "requests.json")["handled"]) == sh.REFUSALS + 11


def test_the_record_waits_until_core_can_write_it(server):
    one = turns(server, 1)
    ask(server, "upgrade", TWO)
    small = server.small
    server.small = lambda cmd, *a, **k: None if cmd[6] == sh.RECORD else small(cmd, *a, **k)
    turns(server, 2, one)
    assert not records(server)
    del server.small
    turns(server, 1)
    assert len(records(server)) == 1


def test_a_prepared_version_with_newer_scripts_starts_the_helper_anew(server, monkeypatch):
    one = turns(server, 1)
    monkeypatch.setattr(sh, "LOADED", sh.LOADED | {"scripts/server_helper.py": "older"})
    turns(server, 6, one)
    assert not one.stop  # a `git pull` alone does nothing
    prepare(server)
    turns(server, 1, one)
    assert one.stop


def test_a_shutdown_during_an_upgrade_is_told_after_it(server):
    note = prepare(server)
    server.images[BUILT] = (*server.images[BUILT][:2], False, None)
    healthy = server.images[OLD]

    def shutdown(h):
        h.images[OLD] = (*healthy[:2], False, None)
        os.kill(os.getpid(), signal.SIGTERM)
    server.fail["podman-compose"] = shutdown
    ask(server, "upgrade", note["offer"])
    one = turns(server, 1)
    assert one.stop and state(server, "requests.json")["doing"]["id"] == ONE
    server.fail.clear()
    server.images[OLD] = healthy
    server.power()
    turns(server, 4)
    assert image_in_use(server) == OLD and last(server) == ("went_back", "interrupted")


# ------------------------------------------------------------------------------------------ the real pieces

def test_small_takes_no_more_than_it_was_told(tmp_path):
    host = sh.Host()
    assert host.small(["cat"], "hello") == "hello" and host.small(["false"], "") is None
    assert host.small(["/not/there"], "") is None and host.small(["true"], "x" * 100_000) in ("", None)
    began = time.monotonic()
    assert host.small(["sh", "-c", "yes"], "", most=100) is None
    assert host.small(["sh", "-c", "sleep 60 & sleep 60"], "", timeout=0.3) is None
    assert time.monotonic() - began < 10
    assert host.small(["head", "-c", "100", "/dev/zero"], "", most=100) == "\0" * 100


def test_both_sides_have_the_same_words():
    for name in ("ACTIONS", "RESULTS", "REASONS", "STAMP"):
        assert getattr(sh, name) == getattr(serverhelper, name)
    assert serverhelper.OPEN == timedelta(seconds=sh.OPEN_S)
    assert serverhelper.FRESH > timedelta(seconds=2 * sh.TELL_S)
    page = (Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static/server.js").read_text()
    for word in sh.REASONS:
        assert re.search(rf"^  {word}: \"", page, re.M), word
    for word in (*sh.ACTIONS, *sh.RESULTS):
        assert re.search(rf"\b{word}: [\[\"]", page), word
