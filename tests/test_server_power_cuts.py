"""The power goes, the helper is killed, the disk is full, or podman leaves containers out of its list, at each step in
turn of an upgrade, a way back and a backup, begun at the terminal or in the dashboard, and then of the helper that
mends it (ADR-0043). With the faked machine of test_server_helper.py. A step is whatever changes something: a
container that is stopped, removed, made or started, one by one as podman and podman-compose do it; each change of a
file; and each time that files are written out to the disk. In every third turn, what was not written out is gone
after the power cut. The first and the last step of each kind are taken; with SW_ALL_CUTS=1 every step is, which took
16 minutes."""
import contextlib
import io
import json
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
from test_server_upkeep import NEW, OLD, backups, do, no_real_fsync, ready, su  # noqa: E402, F401

pytestmark = pytest.mark.sqlite_only(reason="the server commands refuse PostgreSQL")
ALL = os.environ.get("SW_ALL_CUTS") == "1"
NOT_KEPT = ("interrupted", "free_bytes")
SCRIPTS = ("server_upkeep.py", "server_helper.py")
GENERAL = {"run", "ask", "must", "change", "whole", "box", "one_box", "tool", "keep", "sync_dir", "write_new", "say",
           "<lambda>", "do", "write", "writing", "containers", "listing", "absent", "unseen_now", "unseen"}


def by() -> str:
    """The function of the two scripts that this is done for."""
    f = sys._getframe(2)
    while f and (not f.f_code.co_filename.endswith(SCRIPTS) or f.f_code.co_name in GENERAL):
        f = f.f_back
    return f.f_code.co_name if f else ""


def chosen(steps):
    """Of (number, kind), the numbers of the first and the last step of each kind."""
    first, final = {}, {}
    for number, kind in steps:
        first.setdefault(kind, number)
        final[kind] = number
    return [n for n, _ in steps] if ALL else sorted({*first.values(), *final.values()})


class Disk:
    """In a process that ends soon: every change of a file is a step, and the change number `at` is refused, or that
    one and all after it. Removing always works. `h.unsynced` has what a power cut could take back."""
    off = failed = False

    def __init__(self, h, at, stays_full):
        self.h, self.at, self.stays_full, self.writes, h.unsynced, h.written = h, at, stays_full, 0, [], []
        for module, name in ((os, "open"), (os, "mkdir"), (os, "fsync"), (os, "replace"), (os, "rename"),
                             (os, "chmod"), (os, "unlink"), (io, "open"), (su.init_secrets.tempfile, "mkstemp")):
            setattr(module, name, self.change(name, getattr(module, name)))

    def change(self, name, real):
        def call(*args, **kw):
            how = args[1] if name == "open" and len(args) > 1 else ""
            reads = name == "open" and not (how & os.O_CREAT if isinstance(how, int) else set(how) & set("wax+"))
            if self.off or reads or name == "open" and isinstance(args[0], int) or (
                    name == "mkdir" and os.path.isdir(args[0])):
                return real(*args, **kw)
            self.h.tick()
            kind = f"{name} for {by()}"
            if name != "unlink":
                self.writes += 1
                self.h.written.append((self.writes, kind))
                if self.at and (self.writes == self.at or self.stays_full and self.writes > self.at):
                    self.failed = True
                    raise OSError(28, "No space left on device")
            self.off = True
            try:
                before = None if name in ("fsync", "mkstemp", "chmod") or kw else self.there(args[name in (
                    "replace", "rename")])
                got = real(*args, **kw)
                if not kw:
                    self.note(name, args, got, before)
            finally:
                self.off = False
            if name not in ("mkstemp", "chmod") and (name != "fsync" or os.path.isdir(f"/proc/self/fd/{args[0]}")):
                self.h.did(kind)  # else it is of a file that is not in its place yet, or changes nothing that matters
            return got
        return call

    @staticmethod
    def there(path):
        path = Path(path)
        return path.read_bytes() if path.is_file() else None

    def note(self, name, args, got, before):
        todo = self.h.unsynced
        if name == "fsync":
            path = os.readlink(f"/proc/self/fd/{args[0]}")
            is_dir = os.path.isdir(path)
            todo[:] = [t for t in todo if not (os.path.dirname(t[1]) == path and t[0] != "text" if is_dir else
                                               t[:2] == ("text", path))]
            return
        path = os.path.abspath(got[1] if name == "mkstemp" else args[name in ("replace", "rename")])
        if name in ("open", "mkstemp"):
            if before is None:
                todo.append(("made", path, None))
            if ("text", path) not in [t[:2] for t in todo]:
                todo.append(("text", path, before or b""))
        elif name == "mkdir":
            todo.append(("made", path, None))
        elif name in ("replace", "rename"):
            was = os.path.abspath(args[0])
            made = ("made", was, None) in todo
            todo[:] = [(what, path if (what, p) == ("text", was) else p, old) for what, p, old in todo
                       if (what, p) != ("made", was)]
            todo.append(("over", path, before))
            if not made:
                todo.append(("moved", path, was))
        elif name == "unlink":
            made = ("made", path, None) in todo
            todo[:] = [t for t in todo if t[1] != path]
            if not made and before is not None:
                todo.append(("over", path, before))


def lose(h):
    """What was not written out to the disk."""
    for what, path, old in reversed(h.__dict__.pop("unsynced", [])):
        with contextlib.suppress(FileNotFoundError):
            if what == "text":
                if os.path.exists(path):
                    Path(path).write_bytes(old)
            elif what == "moved":
                os.rename(path, old)
            elif old is None:
                shutil.rmtree(path) if os.path.isdir(path) else os.unlink(path)
            else:
                Path(path).write_bytes(old)
                Path(path).chmod(0o600)


class Apart(Machine):
    """The machine in a process that ends soon. `changes`: the steps of the command, that each is a place to cut."""
    new, asked, blind = "", 0, None

    def did(self, what):
        self.new = what

    def tick(self):
        if self.new:
            self.step += 1
            self.changes.append((self.step, self.new))
            self.new = ""
            if self.cut and self.step == self.cut:
                with open(self.tmp / "at the cut", "wb") as f:
                    pickle.dump({k: v for k, v in vars(self).items() if k not in NOT_KEPT}, f)
                os._exit(9)

    def part(self, what):
        self.tick()
        self.did(f"{what} for {by()}")

    def run(self, cmd, *args, **kw):
        before, self.disk.off = self.disk.off, True  # what podman writes is not the subject here
        try:
            got = super().run(cmd, *args, **kw)
        finally:
            self.disk.off = before
        if cmd[:2] == ["podman", "ps"] and got[0] == 0:
            self.asked += 1
            self.lists.append((self.asked, by()))
            at, how, times = self.blind or (0, "", 0)
            if at <= self.asked < at + times:
                rows = json.loads(got[1])
                return 0, json.dumps([] if how == "empty" else rows[1:] if how == "first gone" else rows[:-1])
        return got

    def box(self, cmd):
        got = super().box(cmd)
        if any(isinstance(a, str) and a.endswith(":rw") for a in cmd):
            self.did(f"box for {by()}")
        return got

    def small(self, *args, **kw):
        before, self.disk.off = self.disk.off, True
        try:
            return super().small(*args, **kw)
        finally:
            self.disk.off = before
            self.did(f"exec for {by()}")

    def free_bytes(self, path):
        return 1 << 40


def apart(h, act, cut=0, full=0, stays_full=False, blind=None):
    """Do that in a process of its own. True if it ended at the step `cut`, or if the write number `full` was refused.
    `h` is then as the disk and podman's notes are."""
    pid = os.fork()
    if not pid:
        code = 1
        try:
            h.__class__, h.cut, h.step, h.asked, h.changes, h.lists, h.blind = Apart, cut, 0, 0, [], [], blind
            h.__dict__.pop("free_bytes", None)
            Apart.disk = Disk(h, full, stays_full)
            act(h)
            h.tick()
            h.disk.off = True
            with open(h.tmp / "at the cut", "wb") as f:
                pickle.dump({k: v for k, v in vars(h).items() if k not in NOT_KEPT}, f)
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
    h.__dict__.pop("new", None)
    return code != 0


OUTAGES = (120, 7200, 21 * 86400)


def off(h, how, count=0):
    """`how`: 0 the helper alone is killed, 1 the power goes, 2 and what was not written out is gone. The outages are
    short and long in turn, and in every second one something was stored since the snapshot if the new version ran."""
    if how == 2:
        lose(h)
    if how:
        ran = h.services.get("api", {})
        if count % 2 and ran.get("running") and ran["image"] in (NEW, BUILT):
            h.stored = 0 if h.data else 3
        h.power(OUTAGES[count % 3])


def mended(h):
    """Until the helper has nothing left to do. If podman lists no container it waits for ten minutes."""
    turns(h, 5)
    if left(h):
        one = turns(h, 1)
        h.clock += 600
        turns(h, 5, one)


class Case:
    """One server, and what is begun on it. `how`: "sick", the new version does not become healthy, and the old one
    cannot use the database any more; "refuses", only the second; "idle", somebody had stopped the edge."""

    def __init__(self, base, data, action, how, asker):  # noqa: F811
        self.base, self.data, self.action, self.asker, self.how = base, data, action, asker, how
        self.runs = {"mqtt", "core", "api"} | (set() if how == "idle" else {"edge"})
        self.helped, self.used = False, 0
        self.new, self.ways, self.ready = BUILT if asker == "dashboard" else NEW, set(), None

    def server(self, tmp):
        """Everything up to the moment before it is begun. Made once: the next ones are copies in the same place."""
        kept = tmp.with_name("kept")
        if not self.ready:
            h = self.made(tmp)
            shutil.copytree(tmp, kept, symlinks=True)
            self.ready = pickle.dumps({k: v for k, v in vars(h).items() if k not in NOT_KEPT})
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
        if self.how == "sick":
            h.images[self.new] = (*h.images[self.new][:2], False, None)
        h.refuses = self.how in ("sick", "refuses")
        if self.how == "idle":
            h.services["edge"]["running"] = False
            one = helper(h)
            one.wanted.discard("edge")
            one.write()
        if self.asker == "dashboard":
            ask(h, self.action, {"upgrade": lambda: state(h, "prepared.json")["offer"], "back": lambda: ONE,
                                 "backup": lambda: ""}[self.action](), TWO)
        self.note = state(h, "upkeep.json")
        self.old, self.had, h.text = h.services["core"]["image"], len(backups(h)), ""
        h.typed, self.word = "", {"back": "Rollback"}.get(self.action, self.action.capitalize()) + " complete"
        return h

    def begin(self, h):
        if self.asker == "dashboard":
            helper(h).turn()
        else:
            do(h, *{"upgrade": lambda: upgrade(h), "back": lambda: ("rollback", backups(h)[0]),
                    "backup": lambda: ("backup", "--to", h.tmp / "backups")}[self.action]())

    def ended(self, h):
        """Whether it was said to be done, or the journal says so, on the disk."""
        note = state(h, "upkeep.json")
        told = state(h, "requests.json").get("last") or {}
        if self.word in h.typed or told.get("id") == TWO and told["result"] == "done":
            return True
        return note != self.note and note.get("stage") == "ended" and note.get("status") == 0

    def for_a_person(self, h):
        """It was said, with the commands that end it, and the server runs as it is if it is whole (rule 3). Then the
        person does what was said."""
        note, said = state(h, "upkeep.json"), h.typed + log(h)
        assert "NEEDS ATTENTION" in said or "is started as it is" in said and note["serve"] or note["replacing"], said
        assert "server_upkeep.py rollback" in log(h) or self.action == "backup", said
        self.helped = True
        code, text = cli(h, "status")
        assert code == 1 and "server_helper.py install" in text, text
        assert self.asker == "terminal" or not state(h, "requests.json").get("doing"), said
        if note.get("serve"):
            assert up(h) == self.runs, said
        if h.data or cli(h, "install")[0] or up(h) != self.runs:
            do(h, "rollback", backups(h)[self.had - (self.action == "back")])
            assert cli(h, "install")[0] == 0, said + h.text
        turns(h, 2)

    def check(self, h, ended):
        """What has to be true at the end, wherever it was cut off. `ended`: it was said before to be done."""
        if state(h, "upkeep.json").get("stage") == "person":
            self.for_a_person(h)
        what = h.text + "\n--\n" + log(h) + repr(state(h, "requests.json"))
        assert state(h, "upkeep.json").get("stage") in (None, "ended"), what
        # what ran runs again, as one version, the one in the settings, and what was stopped stays stopped
        assert up(h) == self.runs, what
        assert state(h, "running.json")["wanted"] == sorted(up(h)), what
        (image,) = {c["image"] for s, c in h.services.items() if s != "mqtt"}
        assert image == su.si.image_of(su.si.read_env(h.tmp / "signalweave.env")), what
        target = {"upgrade": self.new, "back": OLD, "backup": self.old}[self.action]
        assert image in (self.old, target) and (self.how != "sick" or image == self.old), what
        assert not ended or self.how == "sick" or image == target, what
        assert self.helped or not (h.stored and h.data), "what was stored since was replaced without a person: " + what
        self.used += bool(h.stored)
        self.told(h, what)
        self.helped, helped = False, self.helped
        if self.asker == "dashboard":
            self.heard(h, image, target, what, helped)
        return image == target

    def told(self, h, what):
        """The data of before, or all of what the snapshots did not have was said after they were put in place."""
        gone = [p for b in backups(h) for p in b.glob("replaced-*/lost*.txt")]
        if not h.data:
            return
        assert self.how in ("sick", "refuses") and gone, what
        after = h.typed[h.said_at[0]:] + log(h)[h.said_at[1]:]
        assert not [p for p in gone if str(p.parent) not in after], what
        assert "Deletions, consent and retention changes" in after, what
        if self.asker == "dashboard" and self.action == "upgrade" and not self.helped:
            assert state(h, "requests.json")["last"]["lost"], what

    def heard(self, h, image, target, what, helped):
        """What the dashboard was told is what happened, and it was not done twice. `helped`: a person ended it."""
        assert not state(h, "requests.json").get("doing"), what
        assert log(h).count(f"Asked for in the dashboard: {self.action} ({TWO})") <= 1
        if (state(h, "requests.json").get("last") or {}).get("id") != TWO:
            assert image == self.old, what  # it was not begun, and an hour later it is too old
            return
        how = last(h)[0]
        assert how in ("done", "not_done", "refused", "went_back", "needs_person"), what
        if self.action == "backup":
            whole = [b for b in backups(h)[self.had:] if su.kept(b / su.MANIFEST).get("files")]
            assert how != "done" or len(whole) == 1, what
        else:
            assert how == "needs_person" if helped else (how == "done") == (image == target), what
        assert records(h)[-1]["request"] == TWO and records(h)[-1]["result"] == how, what
        self.ways.add(how)


CASES = [(action, how, asker) for action, how in (
    ("upgrade", "well"), ("upgrade", "sick"), ("upgrade", "refuses"), ("back", "well"), ("back", "refuses"),
    ("backup", "well"), ("backup", "idle")) for asker in ("terminal", "dashboard")]
cases = pytest.mark.parametrize("action, how, asker", CASES)
fewer = pytest.mark.parametrize("action, how, asker", [c for c in CASES if ALL or c[1] != "idle"])


def left(h):
    """What the helper has to mend, or None."""
    note, doing = state(h, "upkeep.json"), bool(state(h, "requests.json").get("doing"))
    return (note["stage"], note.get("action"), doing) if note.get("stage") in ("stopped", "switching") else (
        "doing",) if doing else None


@cases
def test_the_power_goes_at_any_step_and_again_while_it_is_mended(tmp_path, base, data, action, how, asker):  # noqa: F811
    """Each step of the command, and each step of the helper that mends it, for each way that it can be left; in every
    third turn a third time."""
    case, mending, count = Case(base, data, action, how, asker), {}, [0]

    def kind():
        count[0] += 1
        return count[0] % 3 if asker == "dashboard" else 1 + count[0] % 2

    def one(first):
        h = case.server(tmp_path / "run")
        apart(h, case.begin, cut=first)
        steps, way = h.changes, left(h)
        off(h, kind(), count[0])
        done, way = case.ended(h), left(h) and way
        if way and way not in mending:
            apart(h, lambda h: turns(h, 5))
            mending[way] = chosen(h.changes)
        elif way and mending[way]:
            again = mending[way].pop(0)
            if apart(h, lambda h: turns(h, 5), cut=again):
                off(h, count[0] // 3 % 3, count[0])
                if count[0] % 3 == 0:
                    apart(h, lambda h: turns(h, 5), cut=max(1, again // 2))
                    off(h, 2)
        mended(h)
        case.check(h, done)
        shutil.rmtree(h.tmp)
        return steps, way
    steps, _ = one(0)
    example = {one(at)[1]: at for at in chosen(steps)}
    assert len(steps) > 20, "the steps are not counted"
    for way in set(example) - {None}:
        while mending[way]:
            one(example[way])
    assert case.used > 1 or action != "upgrade", "nothing was ever stored since"
    if asker == "dashboard":
        assert case.ways >= {("backup", "well"): {"done", "not_done"}, ("backup", "idle"): {"done", "not_done"},
                             ("upgrade", "sick"): {"not_done", "went_back"}, ("back", "refuses"): {"refused"},
                             ("back", "well"): {"done", "not_done"}}.get((action, how), {
                                 "done", "not_done", "went_back"})


@fewer
def test_the_disk_is_full_at_any_write_and_then_the_machine_starts_again(
        tmp_path, base, data, action, how, asker):  # noqa: F811
    """Each write refused in turn, or that one and all after it until there is room again."""
    case = Case(base, data, action, how, asker)
    h = case.server(tmp_path / "run")
    apart(h, case.begin)
    writes = chosen(h.written)
    shutil.rmtree(h.tmp)
    assert len(h.written) > 5, "the writes are not counted"
    for n, (at, stays_full) in enumerate((at, full) for at in writes for full in (False, True)):
        if n % 2 and not ALL:  # one of the two ways, in turn
            continue
        n = n // 2 + n // 4
        h = case.server(tmp_path / "run")
        assert apart(h, case.begin, full=at, stays_full=n % 2 == 1 if not ALL else stays_full)
        done = case.ended(h)
        if n // 2 % 2:
            h.power()
            if n % 2:
                apart(h, lambda h: turns(h, 3), full=1, stays_full=True)
        turns(h, 4)
        if state(h, "upkeep.json").get("stage") in ("switching", "stopped"):  # at the terminal, and there it was said
            assert asker == "terminal" and "NEEDS ATTENTION" in h.text, h.text + log(h)
            h.power()
        mended(h)
        case.check(h, done)
        shutil.rmtree(h.tmp)


@fewer
def test_podman_leaves_containers_out_of_its_list(tmp_path, base, data, action, how, asker):  # noqa: F811
    """Once, or for as long as it is asked again: an answer that is wrong is not known, and never "they do not run"."""
    case = Case(base, data, action, how, asker)
    h = case.server(tmp_path / "run")
    apart(h, case.begin)
    asked, ways = chosen(h.lists), [("empty", 4), ("first gone", 4), ("empty", 1), ("last gone", 4)]
    shutil.rmtree(h.tmp)
    for n, at in enumerate(asked):
        for missing, times in ways if ALL else [ways[n % 4]]:
            h = case.server(tmp_path / "run")
            apart(h, case.begin, blind=(at, missing, times))
            done = case.ended(h)
            if n % 2 or left(h):
                h.power()
            mended(h)
            case.check(h, done)
            shutil.rmtree(h.tmp)
