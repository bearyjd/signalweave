"""The power goes, or the helper is killed, at each step in turn of a command of server_upkeep.py and of a request from
the dashboard (ADR-0043). With the faked machine of test_server_helper.py. What was written counts as on the disk."""
import os
import pickle
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
from test_server_helper import (  # noqa: E402, F401 - one is a fixture
    base,
    cli,
    helper,
    log,
    machine,
    state,
    turns,
    upgrade,
)
from test_server_requests import (  # noqa: E402, F401
    BUILT,
    ONE,
    TWO,
    ask,
    data,
    installed,
    last,
    prepare,
    records,
    upgraded,
)
from test_server_upkeep import NEW, OLD, backups, do, image_in_use, no_real_fsync, ready  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")


def cut_at_every_step(tmp_path, base, prepare, args, full=True):  # noqa: F811
    """(host, whether it was cut) as the disk and podman's own notes are after the power went at each step in turn."""
    for at in range(1, 1000):
        h = machine(tmp_path / f"run {at}", base, full)
        assert cli(h, "install")[0] == 0
        prepare(h)
        turns(h, 1)
        h.cut, h.at = at, 0
        h.step = 0
        pid = os.fork()
        if not pid:
            try:
                do(h, *args(h))
            finally:
                os._exit(0)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        if not code:
            assert at > 40, "the steps are not counted"
            return
        assert code == 9
        with open(h.tmp / "at the cut", "rb") as f:
            vars(h).update(pickle.load(f))
        h.cut = 0
        h.power()
        yield h
    raise AssertionError("it never ends")


@pytest.mark.parametrize("fails", [False, True])
def test_a_power_cut_at_any_step_of_an_upgrade(tmp_path, base, fails):  # noqa: F811
    """After the start of the machine one version runs, the one before the upgrade, and the settings name it."""
    def prepare(h):
        h.images[NEW] = (*h.images[NEW][:2], not fails, None)
        h.refuses = fails
    ways = set()
    for h in cut_at_every_step(tmp_path, base, prepare, upgrade):
        stage = state(h, "upkeep.json").get("stage")
        turns(h, 4)
        assert image_in_use(h) == OLD and "edge" in h.services, log(h)
        assert state(h, "upkeep.json").get("stage") in (None, "ended")
        assert ("Going back" in log(h)) == (stage == "switching")
        ways.add(stage)
    assert ways >= {None, "stopped", "switching"}


def test_a_power_cut_at_any_step_of_a_way_back(tmp_path, base):  # noqa: F811
    def prepare(h):
        assert do(h, *upgrade(h))[0] == 0
        h.clock += 5
    ran = []
    for h in cut_at_every_step(tmp_path, base, prepare, lambda h: ("rollback", backups(h)[0])):
        begun = state(h, "upkeep.json")["stage"] == "switching"
        turns(h, 4)
        ran.append(image_in_use(h))
        assert ran[-1] == (OLD if begun else NEW), log(h)
    assert set(ran) == {OLD, NEW}


def test_a_power_cut_at_any_step_of_a_backup(tmp_path, base):  # noqa: F811
    for h in cut_at_every_step(tmp_path, base, lambda h: None, lambda h: ("backup", "--to", h.tmp / "backups")):
        turns(h, 4)
        assert image_in_use(h) == OLD and not [a for a in h.argv if a[0] == "podman-compose"], log(h)


def cut_helper(tmp_path, base, data, begin, reboot):  # noqa: F811
    """The machine or only the helper ends at each step in turn while it carries out a request."""
    for at in range(1, 2000):
        h = installed(tmp_path / f"run {at}", base, data)
        begin(h)
        del h.free_bytes
        one = helper(h)
        h.step, h.cut = 0, at
        pid = os.fork()
        if not pid:
            try:
                one.turn()
                h.cut = h.step + 1
                h.tick()
            finally:
                os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
        with open(h.tmp / "at the cut", "rb") as f:
            vars(h).update(pickle.load(f))
        code = h.cut == at
        h.cut, h.free_bytes = 0, lambda path: 1 << 40
        if reboot:
            h.power()
        yield h, code
        if not code:
            assert at > 40
            return
        shutil.rmtree(h.tmp)


@pytest.mark.parametrize("reboot", [True, False])
@pytest.mark.parametrize("action", ["upgrade", "back", "backup"])
def test_an_end_at_any_step_of_a_request(tmp_path, base, data, action, reboot):  # noqa: F811
    """One version runs afterwards, the settings name it, the request is not done a second time, and the dashboard hears
    what became of it."""
    def begin(h):
        if action == "back":
            upgraded(h)
        ask(h, action, {"upgrade": lambda: prepare(h)["offer"], "back": lambda: ONE, "backup": lambda: ""}[action](),
            TWO)
    ends = set()
    for h, cut in cut_helper(tmp_path, base, data, begin, reboot):
        ask_again = state(h, "requests.json").get("last", {}).get("id") != TWO and TWO not in state(
            h, "requests.json").get("handled", [])
        turns(h, 8)
        image, how = image_in_use(h), last(h)
        assert state(h, "upkeep.json").get("stage") in (None, "ended"), log(h)
        assert not state(h, "requests.json").get("doing")
        if ask_again and reboot:  # it was not begun, and an hour later it is too old
            assert how[0] in (None, "done") and image == (BUILT if action == "back" else OLD)
            continue
        assert state(h, "requests.json")["last"]["id"] == TWO and records(h)[-1]["request"] == TWO
        assert image == {("upgrade", True): BUILT, ("back", True): OLD}.get((action, how[0] == "done"),
                                                                         BUILT if action == "back" else OLD), how
        assert how[1] == (None if how[0] == "done" else "interrupted"), (how, cut)
        ends.add(how[0])
    assert ends == {"done", "not_done", *(["went_back"] if action == "upgrade" else [])}
