"""The power goes, the helper is killed, or the disk is full, at each step in turn of an upgrade, a way back and a
backup, begun at the terminal or in the dashboard, and then of the helper that mends it (ADR-0043). A step is each call
to podman, each line that is written and each change of a file. With the faked machine of test_server_helper.py. What
was written counts as on the disk. All steps take about seven minutes, with SW_ALL_CUTS=1; else each fifth is taken."""
import io
import os
import pickle
import shutil
import sys
import traceback
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
from test_server_helper import (  # noqa: E402, F401 - one is a fixture
    Machine,
    base,
    cli,
    helper,
    log,
    machine,
    state,
    turns,
    up,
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
from test_server_upkeep import NEW, OLD, backups, do, image_in_use, no_real_fsync, ready, su  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
APART = 1 if os.environ.get("SW_ALL_CUTS") == "1" else 5


class Disk:
    """In a process that ends soon: every change of a file is a step too, and the change number `at` is refused, or that
    one and all after it. Removing always works."""
    off = failed = False

    def __init__(self, h, at, stays_full):
        self.h, self.at, self.stays_full, self.writes = h, at, stays_full, 0
        for module, name in ((os, "open"), (os, "mkdir"), (os, "fsync"), (os, "replace"), (os, "chmod"), (os, "unlink"),
                             (io, "open"), (su.init_secrets.tempfile, "mkstemp")):
            setattr(module, name, self.change(name, getattr(module, name)))

    def change(self, name, real):
        def call(*args, **kw):
            how = args[1] if name == "open" and len(args) > 1 else ""
            reads = name == "open" and not (how & os.O_CREAT if isinstance(how, int) else set(how) & set("wax+"))
            if self.off or reads or name == "mkdir" and os.path.isdir(args[0]):
                return real(*args, **kw)
            if name != "fsync":
                self.h.tick()
            if name != "unlink":
                self.writes += 1
                if self.at and (self.writes == self.at or self.stays_full and self.writes > self.at):
                    self.failed = True
                    raise OSError(28, "No space left on device")
            return real(*args, **kw)
        return call


def theirs(name):
    def call(self, *args, **kw):  # what podman and its containers write is not the subject here
        before, self.disk.off = self.disk.off, True
        try:
            return getattr(Machine, name)(self, *args, **kw)
        finally:
            self.disk.off = before
    return call


class Apart(Machine):
    """The machine in a process that ends soon."""
    run, box, small = (theirs(n) for n in ("run", "box", "small"))

    def free_bytes(self, path):
        return 1 << 40


def apart(h, act, cut=0, full=0, stays_full=False):
    """Do that in a process of its own. True if it ended at the step `cut`, or if the write number `full` was refused.
    `h` is then as the disk and podman's notes are."""
    pid = os.fork()
    if not pid:
        code = 1
        try:
            h.__class__, h.cut, h.step = Apart, cut, 0
            h.__dict__.pop("free_bytes", None)
            Apart.disk = Disk(h, full, stays_full)
            act(h)
            h.disk.off = True
            with open(h.tmp / "at the cut", "wb") as f:
                pickle.dump({k: v for k, v in vars(h).items() if k != "interrupted"}, f)
            code = 7 if h.disk.failed else 0
        except BaseException:
            traceback.print_exc()
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 7, 9), "it failed in itself"
    with open(h.tmp / "at the cut", "rb") as f:
        vars(h).update(pickle.load(f))
    h.cut = 0
    return code != 0


class Case:
    """One server, and what is begun on it. `sick`: the new version does not become healthy, and the old one cannot use
    the database any more. `idle`: somebody had stopped the edge."""

    def __init__(self, base, data, action, asker, sick=False, idle=False):  # noqa: F811
        self.base, self.data, self.action, self.asker, self.sick, self.idle = base, data, action, asker, sick, idle
        self.new, self.ways, self.ready = BUILT if asker == "dashboard" else NEW, set(), None

    def server(self, tmp):
        """Everything up to the moment before it is begun. Made once: the next ones are copies in the same place."""
        kept = tmp.with_name("kept")
        if not self.ready:
            h = self.made(tmp)
            shutil.copytree(tmp, kept, symlinks=True)
            self.ready = pickle.dumps({k: v for k, v in vars(h).items() if k not in ("interrupted", "free_bytes")})
            return h
        shutil.copytree(kept, tmp, symlinks=True)
        h = Machine.__new__(Machine)
        vars(h).update(pickle.loads(self.ready))
        h.free_bytes = lambda path: 1 << 40
        return h

    def made(self, tmp):
        h = installed(tmp, self.base, self.data)
        if self.action == "back":
            if self.asker == "dashboard":
                upgraded(h)
            else:
                assert do(h, *upgrade(h))[0] == 0
                h.clock += 5
        elif self.asker == "dashboard" and self.action == "upgrade":
            prepare(h)
        if self.sick:
            h.images[self.new] = (*h.images[self.new][:2], False, None)
            h.refuses = True
        if self.idle:
            h.services["edge"]["running"] = False
            one = helper(h)
            one.wanted.discard("edge")
            one.write()
        if self.asker == "dashboard":
            ask(h, self.action, {"upgrade": lambda: state(h, "prepared.json")["offer"], "back": lambda: ONE,
                                 "backup": lambda: ""}[self.action](), TWO)
        self.note = state(h, "upkeep.json")
        self.old, self.had, h.text = h.services["core"]["image"], len(backups(h)), ""
        return h

    def begin(self, h):
        if self.asker == "dashboard":
            helper(h).turn()
        else:
            do(h, *{"upgrade": lambda: upgrade(h), "back": lambda: ("rollback", backups(h)[0]),
                    "backup": lambda: ("backup", "--to", h.tmp / "backups")}[self.action]())

    def ended(self, h):
        note = state(h, "upkeep.json")
        return note != self.note and note.get("stage") == "ended" and note.get("status") == 0

    def check(self, h, ended):
        """What has to be true at the end, wherever it was cut off. `ended`: the journal said before that it was
        done."""
        what = h.text + "\n--\n" + log(h) + repr(state(h, "requests.json"))
        assert state(h, "upkeep.json").get("stage") in (None, "ended"), what
        # what ran runs again, as one version, the one in the settings, and what was stopped stays stopped
        assert up(h) == {"mqtt", "core", "api"} | (set() if self.idle else {"edge"}), what
        (image,) = {c["image"] for s, c in h.services.items() if s != "mqtt"}
        assert image == su.si.image_of(su.si.read_env(h.tmp / "signalweave.env")), what
        target = {"upgrade": self.new, "back": OLD, "backup": self.old}[self.action]
        assert image in (self.old, target) and (not self.sick or image == self.old), what
        assert not ended or self.sick or image == target, what
        # the data of before, or somebody was told
        assert h.data == 0 or self.sick and "put the snapshot in place" in h.text + what, what
        if self.asker == "dashboard":
            self.heard(h, image, target, what)
        return image == target

    def heard(self, h, image, target, what):
        """What the dashboard was told is what happened, and it was not done twice."""
        assert not state(h, "requests.json").get("doing"), what
        assert log(h).count(f"Asked for in the dashboard: {self.action} ({TWO})") <= 1
        if (state(h, "requests.json").get("last") or {}).get("id") != TWO:
            assert image == self.old, what  # it was not begun, and an hour later it is too old
            return
        how = last(h)[0]
        assert how in ("done", "not_done", "refused", "went_back", "needs_person"), what
        if self.action == "backup":
            whole = [b for b in backups(h)[self.had:] if (b / su.MANIFEST).exists()]
            assert how != "done" or len(whole) == 1, what
        else:
            assert (how == "done") == (image == target), what
        assert records(h)[-1]["request"] == TWO and records(h)[-1]["result"] == how, what
        self.ways.add(how)


CASES = [(action, asker, sick, idle) for action, sick, idle in (
    ("upgrade", False, False), ("upgrade", True, False), ("back", False, False), ("backup", False, False),
    ("backup", False, True)) for asker in ("terminal", "dashboard")]
cases = pytest.mark.parametrize("action, asker, sick, idle", CASES)


def left(h):
    """What the helper has to mend, or None."""
    stage, doing = state(h, "upkeep.json").get("stage"), bool(state(h, "requests.json").get("doing"))
    return (stage, doing) if stage in ("stopped", "switching") or doing else None


@cases
def test_the_power_goes_at_any_step_and_again_while_it_is_mended(tmp_path, base, data, action, asker, sick, idle):  # noqa: F811
    """Each step of the command, and each step of the helper that mends it, for each way that it can be left. The
    helper alone is killed in every other turn."""
    case, seconds, whole, results = Case(base, data, action, asker, sick, idle), {}, set(), set()

    def one(first):
        h = case.server(tmp_path / "run")
        cut = apart(h, lambda h: case.begin(h), cut=first)
        done, way = case.ended(h), left(h)
        if asker == "terminal" or first // APART % 2:
            h.power()
        if way:
            seconds[way] = seconds.get(way, 1 - APART) + APART
            if not apart(h, lambda h: turns(h, 5), cut=seconds[way]):
                whole.add(way)
                seconds[way] = 1 - APART
            elif seconds[way] // APART % 2:
                h.power()
        turns(h, 8)
        results.add(case.check(h, done))
        shutil.rmtree(h.tmp)
        return cut, way
    first, example = 1, {}
    while True:
        cut, way = one(first)
        if not cut:
            break
        example[way] = first
        first += APART
    assert first > 40, "the steps are not counted"
    for way in set(example) - {None}:
        while way not in whole:
            assert one(example[way])[1] == way
    if asker == "dashboard":
        assert case.ways >= {"done", "not_done", "went_back"} - (set() if action == "upgrade" else {"went_back"}) - (
            {"done"} if sick else set())


@cases
@pytest.mark.parametrize("stays_full", [False, True])
def test_the_disk_is_full_at_any_write_and_then_the_machine_starts_again(
        tmp_path, base, data, action, asker, sick, idle, stays_full):  # noqa: F811
    """Each write refused in turn, or that one and all after it until there is room again."""
    case = Case(base, data, action, asker, sick, idle)
    for at in range(1, 1000, (APART + 1) // 2):
        h = case.server(tmp_path / "run")
        failed = apart(h, lambda h: case.begin(h), full=at, stays_full=stays_full)
        done = case.ended(h)
        if at // 3 % 2 or APART == 1 and at % 2:
            h.power()
            if stays_full:
                apart(h, lambda h: turns(h, 3), full=1, stays_full=True)
        turns(h, 4)
        if state(h, "upkeep.json").get("stage") in ("switching", "stopped"):  # at the terminal, and there it was said
            assert asker == "terminal" and "NEEDS ATTENTION" in h.text, h.text + log(h)
            h.power()
            turns(h, 4)
        if state(h, "upkeep.json").get("stage") == "person":  # it was said, and they do what it said
            assert sick and "NEEDS ATTENTION" in h.text + log(h), h.text + log(h)
            assert asker == "terminal" or last(h)[0] == "needs_person"
            said = h.text
            assert do(h, "rollback", backups(h)[-1])[0] in (0, 1) and cli(h, "install")[0] == 0
            h.text += said
        turns(h, 4)
        case.check(h, done)
        shutil.rmtree(h.tmp)
        if not failed:
            break
    assert 5 < at < 999, "the writes are not counted"
