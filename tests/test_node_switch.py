"""Switching the version of a node from the dashboard (ADR-0037): the installer that carries it out and comes back by
itself, cut off at every step, with a stand-in for systemd; the node that writes it down; and what core and the API let
through. No Raspberry Pi and no real systemd."""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pi_install as pi
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import publish_commands
from signalweave_core.service import StillWaiting
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_edge.software import AGAIN_S, Software, start_unit
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events import format_ts, make_event
from signalweave_events.commands import open_command, sign, validate_settings
from signalweave_events.privacy import conforming, violation

OLD, NEW, THIRD = "src-0000000000aa", "src-0000000000bb", "src-0000000000cc"
KEY = b"k" * 64
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def release(root, name, **record):
    """A small version of the software, complete by the installer's own rules."""
    where = root / "releases" / name
    for path in ("scripts/pi_install.py", pi.SOFTWARE):
        (where / path).parent.mkdir(parents=True, exist_ok=True)
        (where / path).write_text(f"# {name}\n")
    cfg = {"broker": "server.lan", "port": 8883, "python": sys.executable, "state_format": pi.STATE_FORMAT,
           "source": pi.source_digest(where, pi.source_files(where)), **record}
    (where / "runtime.json").write_text(json.dumps({k: v for k, v in cfg.items() if v is not None}))
    return where


CHOICE = {"name": "roof", "digest": "0" * 64, "state": "trying", "runs": 1, "instead_of_real": False}


@pytest.fixture
def root(tmp_path):
    """A node with OLD running, NEW prepared, and events that the server has not confirmed."""
    root = tmp_path / ".local/share/signalweave/porch"
    root.mkdir(parents=True, mode=0o700)
    (root / "broker.json").write_text(json.dumps({"broker": "server.lan", "port": 8883}))
    for name, text in (("edge.toml", "# mine\n"), ("ca.crt", "x"), ("mqtt.password", "x"), ("command.key", "k" * 64),
                       ("updates", ""), ("spool.db.restarts", "{}"),
                       ("remote.json", json.dumps({"last_seq": 7, "adapters": {"porch-cam": False},
                                                   "options": {"porch-gps": CHOICE}}))):
        (root / name).write_text(text)
    release(root, OLD), release(root, NEW)
    pi.point(root, "current", OLD)
    pi.point(root, "staged", NEW)
    with sqlite3.connect(root / "spool.db") as db:
        db.execute("CREATE TABLE spool(seq INTEGER PRIMARY KEY AUTOINCREMENT, sent INTEGER, published_at REAL, "
                   "outcome TEXT)")
        # confirmed at a time that is ahead of every clock: only the numbers may count
        db.executemany("INSERT INTO spool(sent, published_at, outcome) VALUES (?, 9e12, ?)",
                       [(1, "accepted"), (0, None), (0, None)])
    db.close()
    return root


class Machine:
    """systemd, the node's program and the clock. `does`: what each version does when it is started."""

    def __init__(self, root, monkeypatch, **does):
        self.root, self.does, self.calls, self.mono = root, {OLD: "works", NEW: "works", **does}, [], 1000.0
        self.running, self.starts, self.failing = OLD, [], set()
        pi.replace(root / pi.STARTED, pi.fingerprint(root).encode())
        monkeypatch.setattr(pi, "systemctl", self.systemctl)
        monkeypatch.setattr(pi, "quiet", self.quiet)
        monkeypatch.setattr(pi, "validate", lambda *a, **k: pi.runtime(*a[:3]))
        monkeypatch.setattr(pi.time, "sleep", self.sleep)
        monkeypatch.setattr(pi.time, "monotonic", lambda: self.mono)

    def spool(self, sql, *args):
        with sqlite3.connect(self.root / "spool.db") as db:
            out = db.execute(sql, args).fetchall()
        db.close()
        return out

    def systemctl(self, *args, timeout=60):
        self.calls.append(args)
        if args[0] in self.failing:
            raise subprocess.CalledProcessError(1, "systemctl")
        if args[0] == "stop" and self.running:  # its last words
            self.spool("INSERT INTO spool(sent, published_at) VALUES (0, 1)")
            self.running = None
        if args[0] == "start":
            self.boot()

    def boot(self):
        """Start what `current` leads to, as systemd does."""
        release = pi.selected(self.root, "current")
        assert (self.root / "releases" / release / "runtime.json").is_file()
        self.starts.append(release)
        pi.replace(self.root / pi.STARTED, pi.fingerprint(self.root).encode())
        self.running = None if self.does[release] == "crashes" else release
        if self.does[release] == "crashes":
            state = json.loads((self.root / "remote.json").read_text())
            state["options"]["porch-gps"].update(runs=3, state="fallback")
            state["adapters"]["porch-gps"] = False
            (self.root / "remote.json").write_text(json.dumps(state))
            (self.root / "spool.db.restarts").write_text("crashed")

    def quiet(self, *command, timeout=20):
        assert command[2] == "is-active"
        return 0, "active" if self.running else "activating"

    def sleep(self, seconds):
        self.mono += seconds
        if not self.running:
            return
        works = self.does[self.running]
        if works in ("works", "refused"):  # what it makes is answered; the oldest first, as the node sends it
            self.spool("INSERT INTO spool(sent) VALUES (0)")
            self.spool("UPDATE spool SET sent=1, outcome=? WHERE sent=0", "rejected" if works == "refused" else
                       "accepted")
        elif works == "old events only":
            self.spool("INSERT INTO spool(sent) VALUES (0)")
            self.spool("UPDATE spool SET sent=1, outcome='accepted' WHERE seq<=4")

    # -- what is asked of it
    def ask(self, to=NEW, **more):
        (self.root / pi.SWITCH).write_text(json.dumps({"from": OLD, "to": to, "seq": 8, "state": "asked", **more}))

    def go(self):
        return pi.switch_version(self.root, "porch", "signalweave-edge-porch.service")

    def ended(self):
        s = pi.journal(self.root)
        return s["state"], s["reason"]

    def check(self, events=3):
        """What has to hold after every end."""
        state, _ = self.ended()
        now = NEW if state == "done" else OLD
        assert pi.selected(self.root, "current") == now and self.running == now
        assert (pi.selected(self.root, "previous"), pi.selected(self.root, "staged")) == (
            (OLD, None) if state == "done" else (None, NEW))
        assert self.spool("SELECT COUNT(*) FROM spool")[0][0] >= events
        assert (self.root / "edge.toml").read_text() == "# mine\n" and "settings" not in pi.journal(self.root)
        state = json.loads((self.root / "remote.json").read_text())
        assert state == {"last_seq": 7, "adapters": {"porch-cam": False}, "options": {"porch-gps": CHOICE}}


# -- how a switch ends --------------------------------------------------------------------------------
def test_a_version_that_delivers_stays_and_the_one_before_is_kept(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask()
    m.go()
    assert m.ended() == ("done", None) and m.starts == [NEW]
    m.check()
    assert all((root / "releases" / r / pi.RAN).is_file() for r in (OLD, NEW))
    assert m.go() is None and m.starts == [NEW]  # the unit runs at each start of the machine, and then does nothing
    # and back again, to the version before
    (root / pi.SWITCH).write_text(json.dumps({"from": NEW, "to": OLD, "seq": 9, "state": "asked"}))
    m.go()
    assert m.ended() == ("done", None) and pi.selected(root, "current") == OLD
    assert pi.selected(root, "previous") == NEW


@pytest.mark.parametrize("does, why, within", [
    ("crashes", "not_started", 10), ("silent", "not_delivered", pi.SWITCH_S + 10),
    ("refused", "not_delivered", pi.SWITCH_S + 10), ("old events only", "not_delivered", pi.SWITCH_S + 10)])
def test_a_version_that_does_not_work_goes_back_and_says_why(root, monkeypatch, does, why, within):
    m = Machine(root, monkeypatch, **{NEW: does})
    m.ask()
    m.go()
    assert m.ended() == ("went_back", why) and m.starts == [NEW, OLD]
    assert m.mono - 1000 <= within and (why == "not_started" or m.mono - 1000 >= pi.SWITCH_S)
    m.check()
    assert not (root / "spool.db.restarts").exists()  # its crashes would make the old one wait before it starts


def test_an_event_in_the_last_moment_counts_and_the_limit_is_of_the_monotonic_clock(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    monkeypatch.setattr(pi.time, "time", lambda: pytest.fail("the clock of the day can be wrong"))
    sleep = m.sleep

    def late(seconds):
        sleep(seconds)
        if m.mono - 1000 >= pi.SWITCH_S:
            m.spool("INSERT INTO spool(sent, outcome) VALUES (1, 'duplicate')")
    monkeypatch.setattr(pi.time, "sleep", late)
    m.ask()
    m.go()
    assert m.ended() == ("done", None)


def test_a_crash_after_a_while_ends_the_trial(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    sleep = m.sleep

    def later(seconds):
        sleep(seconds)
        if m.mono >= 1100 and m.running == NEW:
            m.running = None
    monkeypatch.setattr(pi.time, "sleep", later)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.mono < 1110


def test_no_answer_from_systemd_is_no_crash(root, monkeypatch):
    m = Machine(root, monkeypatch)
    monkeypatch.setattr(pi, "quiet", lambda *a, **k: (127, ""))
    m.ask()
    m.go()
    assert m.ended() == ("done", None)


@pytest.mark.parametrize("step", ["stop", "start"])
def test_a_step_that_systemd_refuses(root, monkeypatch, step):
    m = Machine(root, monkeypatch)
    m.failing = {step}
    m.ask()
    if step == "start":
        with pytest.raises(subprocess.CalledProcessError):  # also of the way back: systemd starts this unit again
            m.go()
    else:  # nothing was stopped, and so nothing has to be started
        m.go()
        assert not m.starts
    assert pi.selected(root, "current") == OLD
    m.failing = set()
    m.go()
    assert m.ended() == ("went_back", "not_started")
    m.check()


def test_a_queue_that_cannot_be_read_proves_nothing(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.spool = lambda *a: []
    (root / "spool.db").write_bytes(b"damaged" * 999)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.starts == [OLD]
    (root / "spool.db").unlink()
    assert pi.newest_event(root) == 0 and not pi.confirmed_after(root, 0) and not (root / "spool.db").exists()


def test_the_installer_reads_the_queue_of_a_real_node(tmp_path):
    """Its file as the node leaves it when it stops, and while it runs."""
    def event(n):
        return make_event(sensor_id="porch-x", node_id="porch", event_type="sensor.health", when=T0, adapter="a",
                          synthetic=True, event_id=f"queue-{n:08d}", metadata={"state": "ok"})
    old = Spool(str(tmp_path / "spool.db"))
    old.enqueue(event(1)), old.enqueue(event(2))
    old.finish()
    last = pi.newest_event(tmp_path)
    assert last == 2 and not pi.confirmed_after(tmp_path, last)
    new = Spool(str(tmp_path / "spool.db"))
    old_ones = [json.loads(p)["event_id"] for _, p in new.pending()]
    new.confirm([(e, "accepted") for e in old_ones])
    new.enqueue(event(3))
    assert len(old_ones) == 2 and not pi.confirmed_after(tmp_path, last)  # those are not from the new version
    new.confirm([("queue-00000003", "rejected")])
    assert not pi.confirmed_after(tmp_path, last)
    new.enqueue(event(4))
    new.confirm([("queue-00000004", "accepted")])
    assert pi.confirmed_after(tmp_path, last)
    new.finish()
    assert pi.newest_event(tmp_path) == 4


# -- what is refused, before anything changes ----------------------------------------------------------
@pytest.mark.parametrize("spoil", [
    lambda r: (r / "releases" / NEW / pi.SOFTWARE).write_text("damaged"),
    lambda r: (r / "releases" / OLD / pi.SOFTWARE).write_text("damaged"),  # what it may have to come back to
    lambda r: (r / "releases" / NEW / pi.SOFTWARE).unlink(),
    lambda r: release(r, NEW, state_format=pi.STATE_FORMAT + 1),
    lambda r: release(r, NEW, state_format=None),
    lambda r: release(r, NEW, broker="elsewhere"),
    lambda r: (r / "releases" / NEW / "runtime.json").unlink(),
    lambda r: (r / "releases" / NEW / "runtime.json").write_text("[]"),
    lambda r: shutil.rmtree(r / "releases" / NEW),
    lambda r: (r / "staged").unlink(),
    lambda r: pi.point(r, "staged", THIRD),
    lambda r: pi.point(r, "current", NEW),
])
def test_a_version_that_may_not_run_is_refused_and_nothing_stops(root, monkeypatch, spoil):
    m = Machine(root, monkeypatch)
    spoil(root)
    before = pi.selected(root, "current")
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "refused") and not m.starts and ("stop",) not in [c[:1] for c in m.calls]
    assert pi.selected(root, "current") == before and m.running == OLD


def test_a_version_that_would_not_start_is_refused_without_repeating_a_password(root, monkeypatch, capsys):
    m = Machine(root, monkeypatch)

    def validate(*a, **k):
        raise pi.BadConfig("rtsp://me:hunter2@cam")
    monkeypatch.setattr(pi, "validate", validate)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "refused") and not m.starts
    said = capsys.readouterr().err
    assert "would not start" in said and "hunter2" not in said


@pytest.mark.parametrize("text", [
    "", "[]", "{", '{"from": "src-0000000000aa"}',
    json.dumps({"from": OLD, "to": "../../x", "state": "trying"}),
    json.dumps({"from": "v1", "to": NEW, "state": "asked"}),
    json.dumps({"from": OLD, "to": OLD, "state": "asked"}), json.dumps({"from": OLD, "to": NEW, "state": "new"}),
    json.dumps({"from": OLD, "to": NEW, "state": "done"}), json.dumps({"from": 1, "to": NEW, "state": "asked"})])
def test_a_journal_that_says_nothing_changes_nothing(root, monkeypatch, text):
    m = Machine(root, monkeypatch)
    (root / pi.SWITCH).write_text(text)
    assert m.go() is None and not m.calls and pi.selected(root, "current") == OLD


def test_what_an_older_installer_put_there_wins(root, monkeypatch):
    m = Machine(root, monkeypatch)
    release(root, THIRD)
    m.ask(state="trying", tries=1)
    pi.point(root, "current", THIRD)
    assert m.go() is None and pi.selected(root, "current") == THIRD and not m.starts
    assert not (root / pi.SWITCH).exists()


# -- cut off at every step ------------------------------------------------------------------------------
class Killed(BaseException):
    """What a kill leaves behind: no `except` of the installer sees it."""


def run_until(m, line, only=None):
    """Run the switch and kill it before the given line of the installer (`only`: of that function) is reached. False
    if it ended before."""
    count = 0

    def trace(frame, event, arg):
        nonlocal count
        if frame.f_code.co_filename != pi.__file__:
            return None
        if event == "line" and only in (None, frame.f_code.co_name):
            count += 1
            if count == line:
                raise Killed
        return trace
    before = sys.gettrace()
    sys.settrace(trace)
    try:
        m.go()
        return False
    except Killed:
        return True
    finally:
        sys.settrace(before)


def whole(root):
    """At any moment: `current` leads to a complete version, and the node can be started."""
    now = pi.selected(root, "current")
    assert now in (OLD, NEW)
    pi.runtime(root, now, "porch")


@pytest.mark.parametrize("power", [False, True], ids=["kill", "power cut"])
@pytest.mark.parametrize("does", ["works", "crashes"])
def test_a_switch_that_is_cut_off_at_any_line_goes_on_and_ends_well(root, monkeypatch, does, power, tmp_path):
    fresh = tmp_path / "fresh"
    shutil.copytree(root, fresh, symlinks=True)
    line = 0
    while True:
        line += 1
        shutil.rmtree(root)
        shutil.copytree(fresh, root, symlinks=True)
        m = Machine(root, monkeypatch, **{NEW: does})
        m.ask()
        cut = run_until(m, line)
        whole(root)
        if cut:
            events = m.spool("SELECT COUNT(*) FROM spool")[0][0]
            if power:  # what ran is gone, and the machine starts what `current` leads to
                m.running = None
                m.boot()
            m.go()
            m.check(events)
        assert m.ended() == (("done", None) if does == "works" else ("went_back", "not_started")), line
        if not cut:
            break
    assert line > 100  # it was cut off at that many places


def test_after_the_second_interruption_the_old_version_comes_back(root, monkeypatch, tmp_path):
    """Cut off again and again at the same place: never without a version, and an end."""
    fresh = tmp_path / "fresh"
    shutil.copytree(root, fresh, symlinks=True)
    ends = set()
    for line in range(1, 30):
        shutil.rmtree(root)
        shutil.copytree(fresh, root, symlinks=True)
        m = Machine(root, monkeypatch)
        m.ask()
        for _ in range(6):
            if not run_until(m, line, "try_version"):
                break
            whole(root)
        m.go()
        assert m.starts.count(NEW) <= pi.TRIES, line
        m.check()
        ends.add(m.ended())
    assert ends == {("done", None), ("went_back", "interrupted")}


def test_a_confirmed_version_stays_although_the_end_was_cut_off_often(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask(state="delivered", tries=2)
    pi.point(root, "current", NEW)
    m.running = NEW
    m.go()
    assert m.ended() == ("done", None) and not m.starts
    m.check()


def test_going_back_does_not_start_the_node_over_and_over(root, monkeypatch):
    """If only the last note could not be written, as on a full disk, the next runs leave the node alone."""
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    m.ask()
    real = pi.note

    def note(root, s, **changes):
        if changes.get("state") == "went_back":
            raise OSError(28, "full")
        real(root, s, **changes)
    monkeypatch.setattr(pi, "note", note)
    for _ in range(4):
        with pytest.raises(OSError):
            m.go()
    assert m.starts == [NEW, OLD]
    monkeypatch.setattr(pi, "note", real)
    m.go()
    m.check()


def test_what_a_person_changed_during_the_trial_stays(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    boot = m.boot

    def with_a_command():
        boot()
        if m.starts == [NEW]:
            state = json.loads((root / "remote.json").read_text())
            state.update(last_seq=9)
            state["adapters"]["porch-wx"] = False
            (root / "remote.json").write_text(json.dumps(state))
    m.boot = with_a_command
    m.ask()
    m.go()
    state = json.loads((root / "remote.json").read_text())
    assert state["last_seq"] == 9 and state["adapters"]["porch-wx"] is False  # the off, and what stops a replay
    assert state["options"] == {"porch-gps": CHOICE}  # the crash was not the fault of the choice


@pytest.mark.parametrize("before, now, after", [
    (None, {"last_seq": 0}, {"last_seq": 0}),  # nothing was set before
    ({"last_seq": 7}, None, {"last_seq": 7}),  # it was lost, and every "off" with it
    ({"last_seq": 7, "options": {"a": {**CHOICE, "state": "fallback"}}}, {"last_seq": 8, "options": {"a": CHOICE}},
     {"last_seq": 8, "options": {"a": CHOICE}}),  # a person chose it again
    ({"last_seq": 7, "options": {"a": CHOICE}}, {"last_seq": 8, "options": {"a": {**CHOICE, "name": "yard"}}},
     {"last_seq": 8, "options": {"a": {**CHOICE, "name": "yard"}}}),
    ({"last_seq": 7, "options": {"a": CHOICE}}, {"last_seq": 8}, {"last_seq": 8}),
    ({"last_seq": 7, "options": {"a": CHOICE}}, {"last_seq": 8, "options": {"a": 5}},
     {"last_seq": 8, "options": {"a": 5}}),
    ({"last_seq": 7, "options": []}, {"last_seq": 8, "options": ["a"]}, {"last_seq": 8, "options": ["a"]}),
    ({"last_seq": 7, "options": {"a": {"name": "x"}}}, {"last_seq": 8, "options": {"a": CHOICE}},
     {"last_seq": 8, "options": {"a": CHOICE}}),
])
def test_which_settings_come_back(root, before, now, after):
    (root / "remote.json").write_text("damaged" if now is None else json.dumps(now))
    got = pi.settings_before(root, before and json.dumps(before))
    assert (now if got is None else json.loads(got)) == after


def test_a_full_disk_does_not_keep_the_node_from_running(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    m.ask()
    real = pi.replace

    def replace(path, content):
        if path.name == "remote.json":
            raise OSError(28, "full")
        real(path, content)
    monkeypatch.setattr(pi, "replace", replace)
    m.go()
    assert m.running == OLD and m.ended() == ("went_back", "not_started")


# -- a person's own commands -----------------------------------------------------------------------------
@pytest.mark.parametrize("state, link, current, ended", [
    ("asked", OLD, OLD, ("went_back", "interrupted")), ("trying", OLD, OLD, ("went_back", "interrupted")),
    ("trying", NEW, OLD, ("went_back", "interrupted")), ("returning", NEW, OLD, ("went_back", "not_delivered")),
    ("delivered", NEW, NEW, ("done", None))])
def test_a_persons_command_ends_what_was_cut_off(root, monkeypatch, state, link, current, ended):
    m = Machine(root, monkeypatch)
    m.ask(state=state, tries=1, reason="not_delivered" if state == "returning" else None)
    pi.point(root, "current", link)
    m.running = None if state == "trying" else link
    pi.settle(root, "x")
    assert pi.selected(root, "current") == current and m.ended() == ended
    pi.settle(root, "x")
    assert m.ended() == ended


def test_a_person_can_still_install_when_neither_version_starts(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask(state="returning", tries=1)
    m.failing = {"start"}
    pi.settle(root, "x")
    assert pi.selected(root, "current") == OLD


# -- the node ----------------------------------------------------------------------------------------------
class Node:
    def __init__(self, root, active=OLD, remote=True, software=True, starts=True):
        self.root, self.now, self.mono, self.started = root, T0, 0.0, []

        def start(node):
            self.started.append(node)
            return starts
        self.software = Software(root, "porch", active=active, start=start, monotonic=lambda: self.mono)
        self.t = MemoryTransport()
        self.node = EdgeNode("porch", [], PrivacyFilter(PrivacyPolicy("production", frozenset()), "porch"), Spool(),
                             self.t, command_clock=lambda: self.now, software=self.software if software else None,
                             remote=RemoteControl(KEY, RemoteState(str(root / "remote.json"))) if remote else None)
        self.node.start()

    def tick(self, seconds=1, **settings):
        self.now += timedelta(seconds=seconds)
        self.mono += seconds
        if settings:
            self.seq = settings.pop("seq", None) or self.node.remote.state.last_seq + 1
            self.t.commands.append(sign(KEY, {"v": 1, "id": "c" * 32, "node": "porch", "seq": self.seq, "set": settings,
                                              "expires": format_ts(self.now + timedelta(hours=1))}))
        before = len(self.t.log)
        self.node.tick(self.now)
        return [json.loads(p) for _, p in self.t.log[before:]]

    def ask(self, to=NEW, frm=OLD, **more):
        out = self.tick(release={"from": frm, "to": to}, **more)
        answer = next(e for e in out if e["event_type"] == "node.command")["metadata"]
        return answer["result"], answer["reason"]


def said(events):
    found = [e["metadata"] for e in events if e["event_type"] == "node.software"]
    return found[-1] if found else None


def test_the_node_says_what_it_has_at_the_start_on_a_change_and_hourly(root):
    n = Node(root)
    first = n.tick()
    assert said(first) == {"active": OLD, "previous": None, "staged": NEW, "switchable": True, "last_switch": "none",
                           "last_to": None, "reason": None, "boot": n.node._boot, "seq": 1}
    assert all(violation(e) is None for e in first)
    assert said(n.tick(3000)) is None
    assert said(n.tick(600))["seq"] == 2
    (root / "staged").unlink()
    assert said(n.tick())["staged"] is None and said(n.tick()) is None
    assert str(root) not in json.dumps(first)  # no path


def test_without_the_flag_or_a_key_nothing_is_said_or_done(root):
    for more in ({"software": False}, {"remote": False}):
        n = Node(root, **more)
        assert said(n.tick()) is None and not n.started
    assert Node(root, software=False).ask() == ("rejected", "unsupported")
    assert not (root / "switch.json").exists()


def test_only_versions_that_can_be_switched_to_are_named(root):
    pi.point(root, "previous", THIRD)
    where = release(root, THIRD)
    n = Node(root)
    assert said(n.tick())["previous"] == THIRD
    (where / "runtime.json").write_text("{}")  # from before this
    assert said(n.tick())["previous"] is None
    assert n.ask(THIRD) == ("rejected", "unsupported")
    release(root, THIRD, state_format=2)
    assert n.software.report()["previous"] is None
    release(root, THIRD)
    (where / pi.SOFTWARE).unlink()
    assert n.software.report()["previous"] is None
    release(root, "jims-version")
    pi.point(root, "staged", "jims-version")  # a person's own name can say too much
    assert n.software.report()["staged"] is None
    own = Node(root, active="jims-version").software.report()
    assert own["active"] is None and own["switchable"] is False


def test_a_command_is_written_down_and_the_second_unit_started_after_the_answer_was_saved(root):
    n = Node(root)
    n.tick()
    saved = []
    start = n.software._start
    n.software._start = lambda node: saved.append(n.node.remote.state.__class__(str(root / "remote.json")).last_seq
                                                  ) or start(node)
    assert n.ask() == ("applied", None) and n.started == ["porch"] and saved == [n.seq]
    assert json.loads((root / "switch.json").read_text()) == {"from": OLD, "to": NEW, "seq": n.seq, "state": "asked"}
    assert (root / "switcher.py").read_text() == f"# {OLD}\n"  # the installer of the version that works
    assert not (root / "switch.json").stat().st_mode & 0o077
    n.tick(AGAIN_S - 2)
    assert len(n.started) == 1
    n.tick(2)
    assert len(n.started) == 2  # in case it was stopped
    assert n.ask(seq=n.seq + 1) == ("rejected", "failed")  # one at a time


@pytest.mark.parametrize("wanted", [
    {"frm": NEW, "to": OLD}, {"frm": THIRD}, {"to": THIRD}, {"to": OLD}, {"to": "../../x"}, {"to": "v2"}, {"to": None}])
def test_a_late_or_invented_command_is_refused(root, wanted):
    n = Node(root)
    assert n.ask(**wanted) == ("rejected", "invalid_setting") and not n.started
    assert not (root / "switch.json").exists()


def test_a_command_is_refused_once_the_link_leads_elsewhere(root):
    n = Node(root)
    pi.point(root, "current", NEW)
    pi.point(root, "previous", THIRD)
    release(root, THIRD)
    assert n.ask(THIRD) == ("rejected", "invalid_setting")


def test_the_same_command_again_does_not_begin_a_second_switch(root, monkeypatch):
    n = Node(root)
    assert n.ask() == ("applied", None)
    seq = n.seq
    # killed before it had saved the answer, and the switch is over: core sends the command again
    Machine(root, monkeypatch).go()
    (root / "remote.json").unlink()
    again = Node(root, active=NEW)
    assert again.ask(seq=seq) == ("applied", None)
    assert pi.journal(root)["state"] == "done" and not again.started
    assert said(again.tick(3600))["last_switch"] == "done"
    # and one that comes late under another number names what was there then
    assert again.ask(seq=seq + 1) == ("rejected", "invalid_setting")


def test_a_command_waits_for_nobody(root):
    import fcntl
    n = Node(root)
    with (root / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # a person installs something
        assert n.ask() == ("rejected", "failed") and not (root / "switch.json").exists()
    assert n.ask() == ("applied", None)


def test_a_disk_that_cannot_be_written(root, monkeypatch):
    import signalweave_edge.software as module
    n = Node(root)
    monkeypatch.setattr(module, "_write", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
    assert n.ask() == ("rejected", "failed")


def test_a_unit_that_does_not_start_ends_the_switch(root):
    n = Node(root, starts=False)
    assert n.ask() == ("applied", None)
    got = n.software.report()
    assert (got["last_switch"], got["reason"], got["last_to"]) == ("went_back", "refused", NEW)
    n.tick(AGAIN_S)
    assert len(n.started) == 1
    # but one that has begun is not called off from here
    (root / "switch.json").write_text(json.dumps({"from": OLD, "to": NEW, "seq": 1, "state": "trying"}))
    n.tick(AGAIN_S)
    assert n.software.report()["last_switch"] == "trying"


def test_what_the_node_says_during_and_after(root):
    s = Software(root, "porch", active=OLD)
    for state, reason, wanted in (("asked", None, ("trying", None)), ("delivered", None, ("trying", None)),
                                  ("returning", "not_delivered", ("trying", None)), ("done", None, ("done", None)),
                                  ("went_back", "not_started", ("went_back", "not_started")),
                                  ("went_back", "/home/x", ("went_back", None)), ("odd", None, ("none", None))):
        (root / "switch.json").write_text(json.dumps({"from": OLD, "to": NEW, "state": state, "reason": reason}))
        got = s.report()
        assert (got["last_switch"], got["reason"]) == wanted
    for text in ("{", "[]", '{"to": 5, "state": "done"}', '{"to": "/x", "state": "done"}'):
        (root / "switch.json").write_text(text)
        assert s.report()["last_to"] is None and s.report()["last_switch"] == "none"


def test_a_fault_in_reading_the_versions_never_stops_the_node(root, monkeypatch):
    n = Node(root)
    monkeypatch.setattr(n.software, "report", lambda: 1 / 0)
    assert any(e["event_type"] == "node.command" for e in n.tick(adapters={"porch-x": {"enabled": False}}))


def test_the_version_is_the_one_that_runs(root):
    import signalweave_edge.software as module
    assert Software(root, "porch").active == Path(module.__file__).resolve().parents[3].name


def test_how_the_second_unit_is_started(tmp_path, monkeypatch):
    fake = tmp_path / "systemctl"
    fake.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/said\nexit $(cat {tmp_path}/code)\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
    (tmp_path / "code").write_text("0")
    assert start_unit("porch") is True
    assert (tmp_path / "said").read_text() == "--user --no-block start signalweave-switch-porch.service\n"
    (tmp_path / "code").write_text("5")
    assert start_unit("porch") is False
    monkeypatch.setenv("PATH", str(tmp_path / "none"))
    assert start_unit("porch") is False


# -- the installer, with real files and, for the switch, a real process ------------------------------------------------
UNIT = ".config/systemd/user/signalweave-switch-porch.service"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """`pi_install.py install` for a node, with a stand-in for systemctl on the PATH that can kill who calls it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    home, keys, tools = tmp_path / ".local/share/signalweave/porch", tmp_path / "keys", tmp_path / "bin"
    keys.mkdir(), tools.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-subj", "/CN=fixture", "-keyout", keys / "ca.key", "-out", keys / "ca.crt"],
                   check=True, capture_output=True)
    (keys / "porch.password").write_text("test-only")
    (keys / "porch.key").write_text("k" * 64)
    (tools / "systemctl").write_text(f"""#!{sys.executable} -I
import os, signal, sqlite3, sys
from pathlib import Path
root, here, args = Path({str(home)!r}), Path({str(tmp_path)!r}), sys.argv[2:]
log = here / "log"
log.write_text((log.read_text() if log.exists() else "") + " ".join(args) + "\\n")
running = here / "running"
if args[0] in ("stop", "restart") or args[:2] == ["disable", "--now"] and "edge" in args[2]:
    running.unlink(missing_ok=True)
if args[0] in ("start", "restart"):
    now = os.readlink(root / "current")[9:]
    running.write_text(now)
    if now not in os.environ.get("BAD", "none"):
        db = sqlite3.connect(root / "spool.db")
        db.execute("CREATE TABLE IF NOT EXISTS spool(seq INTEGER PRIMARY KEY AUTOINCREMENT, sent INTEGER, "
                   "published_at REAL, outcome TEXT)")
        db.execute("INSERT INTO spool(sent, outcome) VALUES (1, 'accepted')")
        db.commit()
    else:
        running.unlink()
if args[0] == "is-active":
    print("active" if running.exists() else "activating")
kill = here / "kill"
if kill.exists():
    left = int(kill.read_text()) - 1
    kill.write_text(str(left))
    if left == 0:
        os.kill(os.getppid(), signal.SIGKILL)
sys.exit(0 if args[0] != "is-active" or running.exists() else 3)
""")
    (tools / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(pi, "probe", lambda: {"linger": True})
    monkeypatch.setattr(pi, "log_lines", lambda *a, **k: "")
    monkeypatch.setattr(pi.time, "sleep", lambda s: None)

    def install(*words, release=OLD):
        args = pi.parser().parse_intermixed_args([
            *(words if words and not words[0].startswith("-") else ("install", *words)), "--node", "porch",
            "--credentials", str(keys), "--release", release, "--python", sys.executable, "--broker", "localhost",
            "--no-check", "--no-wait"])
        return pi.install(args)
    return tmp_path, home, install


def switcher(tmp_path, home, **env):
    """What the second unit runs."""
    return subprocess.run([sys.executable, "-I", str(home / "switcher.py"), "switch", "--node", "porch"],
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=300)


def test_an_install_without_the_flag_is_as_before(installed):
    tmp, home, install = installed
    install()
    install("--stage-only", release=NEW)
    assert not (tmp / UNIT).exists() and not any((home / n).exists() for n in ("updates", "staged", "switcher.py"))
    assert "SW_UPDATES_DIR" not in pi.runtime(home, OLD, "porch")[1]
    unit = (tmp / ".config/systemd/user/signalweave-edge-porch.service").read_text()
    assert unit == pi.unit("porch") and "switch" not in unit
    status = pi.status(home, "porch", "x")
    assert status["remote_updates"] is False and "versions" not in pi.describe(status)
    assert install("--stage-only", release=NEW) == {"staged": NEW, "active": OLD}


def test_the_main_unit_is_byte_for_byte_the_one_that_is_installed_today():
    import hashlib
    assert hashlib.sha256(pi.unit("porch").encode()).hexdigest() == UNIT_TODAY


UNIT_TODAY = "db5e39da90d3c7b7e82ebe9211130bf09ddedfd9c0725a83408208f0b1496daf"


def test_prepare_switch_go_back_and_turn_it_off(installed):
    tmp, home, install = installed
    install("--remote-updates")
    assert (tmp / UNIT).read_text() == pi.switch_unit("porch") and "enable signalweave-switch-porch" in (
        tmp / "log").read_text()
    assert pi.runtime(home, OLD, "porch")[1]["SW_UPDATES_DIR"] == str(home)
    got = install("--stage-only", release=NEW)
    assert got["choose"] is True and "Admin, Versions" in pi.said("install", got)
    assert install("--stage-only", release="mine")["choose"] is False
    install("--stage-only", release=NEW)
    said = Software(home, "porch", active=OLD, start=lambda n: True)
    assert said.report()["staged"] == NEW
    assert said.ask({"from": OLD, "to": NEW}, 5) is None
    assert "not finished yet" in pi.describe(pi.status(home, "porch", "x"))
    done = switcher(tmp, home)
    assert done.returncode == 0 and "done" in done.stdout, done.stderr
    assert [pi.selected(home, slot) for slot in ("current", "previous", "staged")] == [NEW, OLD, None]
    status = pi.describe(pi.status(home, "porch", "x"))
    assert f"to {NEW}, done" in status and "can be switched from the dashboard" in status
    # a version with a fault: the installer of the one that works brings that one back
    install("--stage-only", release=THIRD)
    assert Software(home, "porch", active=NEW).ask({"from": NEW, "to": THIRD}, 6) is None
    assert switcher(tmp, home, BAD=THIRD).returncode == 0
    assert pi.selected(home, "current") == NEW and "it did not start" in pi.describe(pi.status(home, "porch", "x"))
    assert switcher(tmp, home).stdout == "There is no switch to finish.\n"
    # a person's own command ends the story of the last switch, and no version that is prepared is deleted
    install(release="src-0000000000dd")
    install(release="src-0000000000ee")
    assert (home / "releases" / THIRD).is_dir() and not (home / "releases" / OLD).exists()
    assert pi.journal(home) is None
    install("--no-remote-updates", release="src-0000000000ee")
    assert not (tmp / UNIT).exists() and not any((home / n).is_symlink() or (home / n).exists() for n in (
        "updates", "staged", "switch.json", "switcher.py"))
    assert "SW_UPDATES_DIR" not in pi.runtime(home, "src-0000000000ee", "porch")[1]


@pytest.mark.parametrize("at", [1, 2, 3])
def test_a_real_kill_during_a_real_switch(installed, at):
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    assert Software(home, "porch", active=OLD).ask({"from": OLD, "to": NEW}, 5) is None
    (tmp / "kill").write_text(str(at))
    assert switcher(tmp, home, BAD=NEW if at == 3 else "none").returncode == -signal.SIGKILL
    assert pi.selected(home, "current") in (OLD, NEW)
    assert switcher(tmp, home, BAD=NEW if at == 3 else "none").returncode == 0
    assert pi.journal(home)["state"] == ("went_back" if at == 3 else "done")
    assert (tmp / "running").read_text() == pi.selected(home, "current") == (OLD if at == 3 else NEW)


def test_an_install_that_fails_takes_the_second_unit_back(installed, monkeypatch):
    tmp, home, install = installed
    install()

    def fails(service):
        raise subprocess.CalledProcessError(1, "systemctl")
    monkeypatch.setattr(pi, "restart", fails)
    with pytest.raises(subprocess.CalledProcessError):
        install("--remote-updates")
    assert not (tmp / UNIT).exists() and not (home / "updates").exists()


def test_what_the_flag_needs_and_a_unit_of_somebody_else(installed):
    tmp, home, install = installed
    (tmp / "keys/porch.key").unlink()
    with pytest.raises(ValueError, match="--remote-updates needs --remote-settings"):
        install("--remote-updates")
    install()
    (tmp / "keys/porch.key").write_text("k" * 64)
    for flag in ("--remote-updates", "--no-remote-updates"):
        with pytest.raises(ValueError, match="cannot be combined with --stage-only"):
            install(flag, "--stage-only", release=NEW)
    (tmp / UNIT).write_text("mine")
    with pytest.raises(ValueError, match="existing switch unit"):
        install("--remote-updates")
    install(release=NEW)


def test_remove_takes_the_second_unit_away_too(installed):
    tmp, home, install = installed
    install("--remote-updates")
    install("remove", "--discard")
    assert not home.exists() and not (tmp / UNIT).exists()
    assert "disable --now signalweave-switch-porch.service" in (tmp / "log").read_text()


def test_preparing_on_several_nodes(monkeypatch, tmp_path, capsys):
    import pi_deploy
    ran = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda host, sent, given: ran.append((host, given)) or (
        1 if "yard" in host else 0))
    keys = tmp_path / "keys"
    keys.mkdir()
    for name in ("ca.crt", "porch.password", "garden.password", "yard.password"):
        (keys / name).write_text("x")
    common = ["--host", "u@pi", "--node", "porch", "--broker", "10.0.0.5", "--credentials", str(keys)]

    def run(*words):
        ran.clear()
        return pi_deploy.run(pi_deploy.parser().parse_intermixed_args([*common, *words]))
    assert run("--stage-only", "--also", "yard=u@yard", "--also", "nobody=u@x", "--also", "garden=u@garden") == 1
    assert [(host, given[2]) for host, given in ran] == [("u@pi", "porch"), ("u@yard", "yard"), ("u@garden", "garden")]
    assert len({given[given.index("--release") + 1] for _, given in ran}) == 1  # the same version everywhere
    assert "Not done for nobody" in capsys.readouterr().err
    assert run("--stage-only", "--also", "garden=u@garden") == 0
    for words in (("--also", "garden=u@garden"), ("--stage-only", "--also", "u@garden"),
                  ("--stage-only", "--also", "../x=u@garden")):
        with pytest.raises(ValueError):
            run(*words)
        assert not ran
    assert run("--remote-updates") == 0 and "--remote-updates" in ran[0][1]
    assert run("--no-remote-updates") == 0 and "--no-remote-updates" in ran[0][1]
    assert run() == 0 and not any("remote-updates" in word for word in ran[0][1])


# -- the vocabulary, core and the API -----------------------------------------------------------------------
@pytest.mark.parametrize("value, ok", [
    ({"from": OLD, "to": NEW}, True), ({"from": OLD, "to": OLD}, False), ({"from": OLD}, False), ({"to": NEW}, False),
    ({"from": OLD, "to": NEW, "url": "https://x"}, False), ({"from": OLD, "to": "https://x/y"}, False),
    ({"from": OLD, "to": "v2"}, False), ({"from": OLD, "to": "src-0000000000BB"}, False),
    ({"from": OLD, "to": NEW + "\n"}, False), ({"from": OLD, "to": 5}, False), (NEW, False), (None, False),
    ([], False)])
def test_a_command_names_both_ends_and_nothing_else(value, ok):
    assert (validate_settings({"release": value}) is None) is ok
    assert validate_settings({"release": value, "adapters": {"porch-x": {"enabled": True}}}) is not None


def test_a_report_can_hold_no_text():
    for bad in ("/home/x", "v2", "src-xyz", 5):
        assert conforming("node.software", {"active": bad, "reason": bad}) == {
            **dict.fromkeys(conforming("node.software", {})), "active": None, "reason": None}


_n = [0]


def put(core, at=None, kind="node.software", sensor="porch-supervisor", node="porch", **meta):
    _n[0] += 1
    at = at or datetime.now(timezone.utc)
    meta = meta if kind != "node.software" else {
        "active": OLD, "previous": None, "staged": NEW, "switchable": True, "last_switch": "none", "last_to": None,
        "reason": None, "boot": 1, "seq": _n[0], **meta}
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at, adapter="edge-supervisor", synthetic=True,
                   event_id=f"switch-{_n[0]:08d}", metadata=meta)
    return core.ingest(json.dumps(e.to_dict()), at)


@pytest.fixture
def core(tmp_path):
    c = CoreService(str(tmp_path / "core.db"))
    yield c
    c.close()


def test_core_goes_by_the_supervisors_last_word(core):
    assert put(core, seq=5, boot=9, last_switch="done", last_to=OLD) == "accepted"
    assert put(core, seq=4, boot=9, last_switch="trying") == "accepted"  # it was put off, and comes late
    assert put(core, seq=6, boot=9, sensor="porch-plugin", staged=None) == "accepted"
    assert put(core, kind="sensor.health", sensor="yard-x", node="yard", state="ok") == "accepted"
    porch, yard = core.node_software()
    assert (porch["last_switch"], porch["staged"], porch["waiting"]) == ("done", NEW, False)
    assert set(porch) == {"node_id", "reported", "active", "previous", "staged", "switchable", "last_switch", "last_to",
                          "reason", "waiting"}
    assert yard["reported"] is None and yard["active"] is None and yard["switchable"] is None


def test_one_switch_waits_at_a_time_and_an_off_ends_it(core, tmp_path):
    now = datetime.now(timezone.utc)
    put(core, now)
    seq = core.queue_command("porch", {"release": {"from": OLD, "to": NEW}}, now, "ann")
    assert core.node_software()[0]["waiting"] is True
    with pytest.raises(StillWaiting):
        core.queue_command("porch", {"release": {"from": OLD, "to": THIRD}}, now, "ann")
    (tmp_path / "porch.key").write_text(KEY.decode())
    sent = []
    publish_commands(core, tmp_path, lambda topic, raw: sent.append(raw), now)
    doc, why = open_command(KEY, sent[0], "porch")
    assert why == "ok" and doc["set"] == {"release": {"from": OLD, "to": NEW}}
    # an "off" goes ahead of everything, and a switch is not sent again after it: a person asks again
    core.queue_command("porch", {"adapters": {"porch-cam": {"enabled": False}}}, now, "ann")
    states = {c["seq"]: c["result"] for c in core.commands()}
    assert states[seq] == "replaced" and len(states) == 2 and core.node_software()[0]["waiting"] is False
    record = next(d for _, k, d in core.audit_log() if k == "node.command.queued")
    assert record["release"] == {"from": OLD, "to": NEW} and record["by"] == "ann"


@pytest.fixture
def app(core, tmp_path):
    pytest.importorskip("fastapi")
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)


PW = "correct horse battery"


def client(app, role):
    from fastapi.testclient import TestClient
    c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False, headers={"x-signalweave": "1"})
    assert c.post("/api/login", json={"username": role, "password": PW}).status_code == 200
    return c


def push(c, frm=OLD, to=NEW, **more):
    return c.post("/api/nodes/porch/settings", json={"release": {"from": frm, "to": to}, **more})


def queued(core):
    return [json.loads(raw) for (raw,) in core.db.execute("SELECT settings FROM node_commands ORDER BY seq").fetchall()]


def test_a_switch_needs_an_admin_and_the_password(core, app):
    put(core)
    a = client(app, "admin")
    for more in ({}, {"password": "wrong"}, {"password": 5}):
        r = push(a, **more)
        assert r.status_code == 403 and "to switch the version of a node" in r.text
    for role in ("viewer", "operator"):
        assert push(client(app, role), password=PW).status_code == 403
    assert not queued(core)
    r = push(a, password=PW)
    assert r.status_code == 200 and queued(core) == [{"release": {"from": OLD, "to": NEW}}]
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("auth.confirm_failed") == 1 and "node.command.queued" in kinds
    assert PW not in json.dumps(core.audit_log())
    assert push(a, password=PW).status_code == 409  # that one waits
    seq = r.json()["seq"]
    core.db.execute("UPDATE node_commands SET state='applied' WHERE seq=?", (seq,))
    core.db.commit()
    got = a.get("/api/commands").json()[0]
    assert got["revertable"] is False and got["settings"] == {"release": {"from": OLD, "to": NEW}}
    assert a.post("/api/nodes/porch/settings/revert", json={"seq": seq, "password": PW}).status_code == 409


@pytest.mark.parametrize("node, wanted, code", [
    ({}, {"to": THIRD}, 409), ({}, {"frm": THIRD}, 409), ({"staged": None}, {}, 409), ({"active": THIRD}, {}, 409),
    ({"last_switch": "trying"}, {}, 409), ({"switchable": False}, {}, 422), (None, {}, 422), ({}, {"to": "v2"}, 422),
    ({"staged": None, "previous": NEW}, {}, 200)])
def test_only_what_the_node_has_named_can_be_asked_for(core, app, node, wanted, code):
    if node is None:
        put(core, kind="sensor.health", sensor="porch-cam", state="ok")
    else:
        put(core, **node)
    assert push(client(app, "admin"), password=PW, **wanted).status_code == code
    assert len(queued(core)) == (code == 200)


def test_the_password_is_not_tried_for_what_is_refused_anyway(core, app):
    put(core)
    assert push(client(app, "admin"), to=THIRD, password="wrong").status_code == 409
    assert not [k for _, k, _ in core.audit_log() if k == "auth.confirm_failed"]


def test_who_reads_it(core, app):
    put(core)
    got = client(app, "operator").get("/api/nodes/software").json()
    assert got["server"] and got["nodes"][0]["staged"] == NEW
    v = client(app, "viewer")
    assert v.get("/api/nodes/software").status_code == 403
    assert v.get("/api/events?type=node.software").json() == []
    for path in ("/api/events", "/api/attention", "/api/sensors", "/api/summary", "/api/sensors/timeline"):
        r = v.get(path)
        assert "node.software" not in r.text and OLD not in r.text and NEW not in r.text, path
