"""Switching the version of a node from the dashboard (ADR-0037): the installer that carries it out and comes back by
itself, cut off at every step, with a stand-in for systemd; the node that writes it down; and what core and the API let
through. No Raspberry Pi and no real systemd."""
import contextlib
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pi_install as pi
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import publish_commands
from signalweave_core.service import StillWaiting, Unrevertable
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_edge.software import AGAIN_S, GIVE_UP_S, Software, start_unit
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events import format_ts, make_event
from signalweave_events.commands import open_command, sign, validate_settings
from signalweave_events.privacy import conforming, violation
from signalweave_sdk import Capabilities, SensorAdapter
from test_sensor_options_api import client_with, codes_left
from test_sensor_options_api import phone as an_admin_with_a_phone

phone = an_admin_with_a_phone  # the fixture

OLD, NEW, THIRD = "src-0000000000aa", "src-0000000000bb", "src-0000000000cc"
KEY = b"k" * 64
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def digest_of(where):
    return hashlib.sha256((where / "scripts/pi_install.py").read_bytes()).hexdigest()


def release(root, name, **record):
    """A small version of the software, complete by the installer's own rules."""
    where = root / "releases" / name
    for path in ("scripts/pi_install.py", pi.SOFTWARE):
        (where / path).parent.mkdir(parents=True, exist_ok=True)
        (where / path).write_text(f"# {name}\n")
    cfg = {"broker": "server.lan", "port": 8883, "python": sys.executable, "state_format": pi.STATE_FORMAT,
           "source": pi.source_digest(where, pi.source_files(where)), "installer": digest_of(where), **record}
    (where / "runtime.json").write_text(json.dumps({k: v for k, v in cfg.items() if v is not None}))
    return where


CHOICE = {"name": "roof", "digest": "0" * 64, "state": "trying", "runs": 1, "instead_of_real": False}


@pytest.fixture(autouse=True)
def in_memory(tmp_path, monkeypatch):
    """The account's own directory, which a reboot empties."""
    (tmp_path / "run").mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    return tmp_path / "run"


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
        self.running, self.starts, self.failing, self.boots = OLD, [], set(), 1
        pi.replace(root / pi.STARTED, pi.fingerprint(root).encode())
        monkeypatch.setattr(os, "fsync", lambda fd: None)  # slow on a real disk, and no test here can tell
        monkeypatch.setattr(pi, "systemctl", self.systemctl)
        monkeypatch.setattr(pi, "quiet", self.quiet)
        monkeypatch.setattr(pi, "validate", lambda *a, **k: pi.runtime(*a[:3]))
        monkeypatch.setattr(pi, "this_boot", lambda: f"boot-{self.boots}")
        monkeypatch.setattr(pi, "version_of", lambda pid: self.running if pid == "7" else None)
        monkeypatch.setattr(pi.time, "sleep", self.sleep)
        monkeypatch.setattr(pi.time, "monotonic", lambda: self.mono)

    def spool(self, sql, *args):
        with sqlite3.connect(self.root / "spool.db") as db:
            out = db.execute(sql, args).fetchall()
        db.close()
        return out

    def systemctl(self, *args, timeout=60):
        self.calls.append(args)
        args = args[args[0] == "--no-block":]
        if args[0] in self.failing:
            raise subprocess.CalledProcessError(1, "systemctl")
        if args[0] in ("stop", "restart") and self.running:  # its last words
            self.spool("INSERT INTO spool(sent, published_at) VALUES (0, 1)")
            self.running = None
        if args[0] in ("start", "restart") and not self.running:  # one that runs goes on as it is
            self.boot()

    def boot(self):
        """Start the unit, as systemd does: `run` starts the version on trial, or what `current` leads to."""
        release = pi.on_trial(self.root) or pi.selected(self.root, "current")
        assert (self.root / "releases" / release / "runtime.json").is_file()
        self.starts.append(release)
        self.waits = (self.root / "spool.db.restarts").exists()  # it would wait before it starts
        with contextlib.suppress(OSError):
            pi.replace(self.root / pi.STARTED, pi.fingerprint(self.root, release).encode())
        self.running = None if self.does[release] == "crashes" else release
        if self.does[release] == "crashes":
            state = json.loads((self.root / "remote.json").read_text())
            state["options"]["porch-gps"].update(runs=3, state="fallback")
            (self.root / "remote.json").write_text(json.dumps(state))
            (self.root / "spool.db.restarts").write_text("crashed")

    def quiet(self, *command, timeout=20):
        assert command[2] == "show"
        return 0, (f"ActiveState=active\nInvocationID={len(self.starts)}\nMainPID=7" if self.running else
                   "ActiveState=activating\nInvocationID=\nMainPID=0")

    def reboot(self):
        """What ran is gone, and what was in memory. The machine starts the node by itself."""
        self.running, self.boots = None, self.boots + 1
        self.boot()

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
        return pi.switch_version(self.root, "signalweave-edge-porch.service")

    def ended(self):
        s = pi.journal(self.root)
        return s["state"], s["reason"]

    def check(self, events=3):
        """What has to hold after every end."""
        state, _ = self.ended()
        now = NEW if state == "done" else OLD
        assert pi.selected(self.root, "current") == now and self.running == now
        assert pi.on_trial(self.root) is None
        assert (pi.selected(self.root, "previous"), pi.selected(self.root, "staged")) == (
            (OLD, None) if state == "done" else (None, NEW))
        assert self.spool("SELECT COUNT(*) FROM spool")[0][0] >= events
        assert (self.root / "edge.toml").read_text() == "# mine\n"
        assert not {"settings", "seen"} & set(pi.journal(self.root))
        state = json.loads((self.root / "remote.json").read_text())
        assert state == {"last_seq": 7, "adapters": {"porch-cam": False}, "options": {"porch-gps": CHOICE}}


# -- how a switch ends --------------------------------------------------------------------------------
def test_a_version_that_delivers_stays_and_the_one_before_is_kept(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask()
    ended = m.go()
    assert m.ended() == ("done", None) and m.starts == [NEW] and not m.waits
    assert pi.last_switch(root) == {"from": OLD, "to": NEW, "state": "done", "reason": None}
    assert ended["to"] == NEW  # for what is said on the terminal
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
    assert m.ended() == ("went_back", why) and m.starts == [NEW, OLD] and not m.waits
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


def test_no_answer_from_systemd_is_no_crash_and_no_proof(root, monkeypatch):
    m = Machine(root, monkeypatch)
    answers, count = m.quiet, [0]

    def now_and_then(*a, **k):
        count[0] += 1
        return answers(*a, **k) if count[0] % 5 > 1 else (127, "")
    monkeypatch.setattr(pi, "quiet", now_and_then)
    m.ask()
    m.go()
    assert m.ended() == ("done", None)
    monkeypatch.setattr(pi, "quiet", lambda *a, **k: (127, ""))
    (root / pi.SWITCH).write_text(json.dumps({"from": NEW, "to": OLD, "seq": 9, "state": "asked"}))
    m.go()
    assert m.ended() == ("went_back", "not_delivered") and m.running == NEW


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


class Watcher(SensorAdapter):
    """Has something left to tell when it is stopped, as a camera that was following somebody."""
    synthetic = True
    asked = 0

    def capabilities(self):
        return Capabilities(("vision.person.entered",), 1000.0)

    def poll(self, now):
        return []

    def last_events(self):
        self.asked += 1
        return [make_event(sensor_id=self.sensor_id, node_id="porch", event_type="vision.person.entered", when=T0,
                           adapter="a", synthetic=True, event_id=f"left-{self.sensor_id}", zone=zone,
                           metadata={"track_id": "1"}) for zone in ("Drive", "Hidden")]


def test_what_was_open_when_the_old_version_stopped_is_sent_and_proves_nothing(tmp_path):
    def run(adapters):
        t = MemoryTransport()
        node = EdgeNode("porch", adapters, PrivacyFilter(PrivacyPolicy("production", frozenset({"Hidden"})), "porch"),
                        Spool(str(tmp_path / "spool.db")), t, require_ack=True)
        node.start()
        return node, t
    broken = Watcher("porch-broken", "porch")
    broken.stop = lambda: 1 / 0
    cam, off = Watcher("porch-cam", "porch"), Watcher("porch-off", "porch")
    node, _ = run([broken, cam, off])
    node.disabled.add("porch-off")
    node.stop(T0)
    last = pi.newest_event(tmp_path)
    assert last >= 1 and cam.asked == 1
    # the new version sends it, and only that: the server has confirmed nothing yet that this version made
    node, t = run([])
    node.flush()
    events = [json.loads(p) for _, p in t.log]
    mine = [e for e in events if e["event_type"] == "vision.person.entered"]
    assert [(e["event_id"], e["zone"]) for e in mine] == [("left-porch-cam", "Drive")]  # not of a hidden zone, nor of
    assert "Hidden" not in json.dumps(events)  # a sensor that is off
    t.acks = [(e["event_id"], "accepted") for e in events]
    node.flush()
    assert not pi.confirmed_after(tmp_path, last)
    node.tick(T0 + timedelta(seconds=1))
    node.spool.enqueue(make_event(sensor_id="porch-x", node_id="porch", event_type="sensor.health", when=T0,
                                  adapter="a", synthetic=True, event_id="new-00000001", metadata={"state": "ok"}))
    t.acks = [("new-00000001", "accepted")]
    node.flush()
    assert pi.confirmed_after(tmp_path, last)
    node.stop(T0)


def test_a_sensor_that_spoils_the_end_does_not_keep_the_others_from_theirs(tmp_path, caplog):
    first, last = Watcher("porch-first", "porch"), Watcher("porch-last", "porch")
    bad = first.last_events()[0]
    bad.zone = ["Drive"]  # as a plugin of somebody else might
    first.last_events = lambda: [bad, *Watcher("porch-first", "porch").last_events()]
    spool = Spool(str(tmp_path / "spool.db"))
    node = EdgeNode("porch", [first, last], PrivacyFilter(PrivacyPolicy("production", frozenset({"Hidden"})), "porch"),
                    spool, MemoryTransport())
    ends = []
    spool.finish = lambda: ends.append(1)
    node.stop(T0)
    kept = [e for (e,) in spool.db.execute("SELECT event_id FROM spool ORDER BY seq")]
    assert kept == ["left-porch-first", "left-porch-last"] and ends == [1]
    assert "porch-first: its last event is not kept: TypeError" in caplog.text
    node._settle = lambda: 1 / 0
    with pytest.raises(ZeroDivisionError):
        node.stop(T0)
    assert ends == [1, 1]


# -- what is refused, before anything changes ----------------------------------------------------------
@pytest.mark.parametrize("spoil", [
    lambda r: (r / "releases" / NEW / pi.SOFTWARE).write_text("damaged"),
    lambda r: (r / "releases" / OLD / pi.SOFTWARE).write_text("damaged"),  # what it may have to come back to
    lambda r: (r / "releases" / NEW / pi.SOFTWARE).unlink(),
    lambda r: release(r, NEW, state_format=pi.STATE_FORMAT + 1),
    lambda r: release(r, NEW, state_format=None),
    lambda r: release(r, NEW, broker="elsewhere"),
    lambda r: (r / "releases" / NEW / "apps/edge/signalweave_edge/x.so").write_bytes(b"x"),
    lambda r: (r / "releases" / NEW / "apps/edge/signalweave_edge/x").symlink_to("/usr/lib"),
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
    assert m.go()["reason"] == "refused"
    assert m.ended() == ("went_back", "refused") and not m.starts and ("stop",) not in [c[:1] for c in m.calls]
    assert pi.selected(root, "current") == before and m.running == OLD


def test_an_empty_directory_and_files_beside_the_sources_do_no_harm(root, monkeypatch):
    (root / "releases" / NEW / "apps/edge/empty").mkdir()
    (root / "releases" / NEW / "venv").mkdir()
    (root / "releases" / NEW / "venv/x.so").write_bytes(b"x")
    m = Machine(root, monkeypatch)
    m.ask()
    m.go()
    assert m.ended() == ("done", None)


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


ASKED_AT = 1_800_000_000  # the number of a command is the second it was made in
ZONES = [{"name": "Yard", "polygon": [[0, 0], [1, 0], [1, 1]]}]
LINES = [{"name": "Gate", "points": [[0.1, 0.5], [0.9, 0.5]]}]


@pytest.mark.parametrize("does", ["works", "silent", "loses the file"])
def test_zones_and_lines_stay_over_a_switch(root, monkeypatch, does):
    """An empty list is a setting too: it takes away the lines of edge.toml."""
    m = Machine(root, monkeypatch, **{NEW: "works" if does == "works" else "silent"})
    state = RemoteState(str(root / "remote.json"))
    state.zones, state.lines = {"porch-cam": ZONES}, {"porch-cam": LINES, "porch-yard": []}
    kept = {"digest": "0" * 64}
    state.option_zones = {"porch-door": {"front": {**kept, "zones": ZONES}}}
    state.option_lines = {"porch-door": {"front": {**kept, "lines": LINES}}}
    state.save()
    real = pi.look

    def look(service):  # the version on trial reads the file and writes it, as with each command
        if m.starts == [NEW] and (root / "remote.json").exists():
            RemoteState(str(root / "remote.json")).save()
            if does == "loses the file" and m.mono > 1100:
                (root / "remote.json").unlink()
        return real(service)
    monkeypatch.setattr(pi, "look", look)
    m.ask()
    m.go()
    assert m.ended()[0] == ("done" if does == "works" else "went_back")
    after = RemoteState(str(root / "remote.json"))
    assert (after.zones, after.lines) == (state.zones, state.lines)
    assert (after.option_zones, after.option_lines) == (state.option_zones, state.option_lines)


def test_a_version_from_before_the_lines_is_not_offered_and_not_started(root, monkeypatch):
    """It would drop the lines at its next command, and an empty list that ended those of edge.toml with them."""
    release(root, NEW, state_format=1)
    assert pi.STATE_FORMAT > 1 and Node(root).software.report()["staged"] is None
    assert Node(root).ask() == ("rejected", "unsupported")
    m = Machine(root, monkeypatch)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "refused") and m.starts == [] and m.running == OLD


def test_settings_that_are_gone_after_a_trial_come_back_as_they_were_seen_last(root, monkeypatch):
    """Commands reach the node during the trial, and the server has confirmed the answers: the queue is empty."""
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    first = {"last_seq": ASKED_AT, "last_result": "applied", "adapters": {"porch-gps": True}, "done": [ASKED_AT],
             "known_from": ASKED_AT, "options": {"porch-gps": CHOICE}}
    (root / "remote.json").write_text(json.dumps(first))
    real, looks = pi.look, []

    def look(service):
        looks.append(1)
        if len(looks) == 1 and m.starts == [NEW]:
            state = RemoteState(str(root / "remote.json"))
            state.adapters["porch-gps"] = False
            state.answered(ASKED_AT + 60, "applied", None)
            state.answered(ASKED_AT + 90, "rejected", "expired")
            state.save()
        elif len(looks) == 9:
            looks[0] = "seen" in pi.journal(root)  # another run of the second unit can need it
            (root / "remote.json").unlink()
        return real(service)
    monkeypatch.setattr(pi, "look", look)
    m.ask(seq=ASKED_AT)
    m.go()
    assert m.ended() == ("went_back", "not_delivered") and "seen" not in pi.journal(root)
    state = RemoteState(str(root / "remote.json"))
    assert (state.last_seq, state.last_result, state.last_reason) == (ASKED_AT + 90, "rejected", "expired")
    assert state.adapters == {"porch-gps": False} and state.done == [ASKED_AT, ASKED_AT + 60]
    assert state.options == {"porch-gps": CHOICE} and looks[0] is True


@pytest.mark.parametrize("last_seq, wanted", [
    (ASKED_AT + 90, ASKED_AT + 90), (ASKED_AT + 86400, ASKED_AT + 86400), (ASKED_AT + 86401, ASKED_AT),
    (2**62, ASKED_AT), (ASKED_AT - 1, ASKED_AT), ("9", ASKED_AT), (None, ASKED_AT), (True, ASKED_AT),
    (-5, ASKED_AT), (1e300, ASKED_AT)])
def test_a_number_that_the_server_cannot_have_given_is_not_remembered(root, monkeypatch, last_seq, wanted):
    Machine(root, monkeypatch)
    before = {"last_seq": ASKED_AT, "last_result": "applied", "done": [ASKED_AT], "adapters": {}}
    now = {"last_seq": last_seq, "last_result": "rejected", "done": [last_seq], "known_from": 2**62,
           "adapters": {"porch-gps": False}}
    s = {"from": OLD, "to": NEW, "seq": ASKED_AT, "state": "trying", "settings": json.dumps(before)}
    (root / "remote.json").write_text(json.dumps(now))
    pi.watch_settings(root, s)
    got = json.loads(s["seen"])
    assert got == (now if wanted == last_seq != ASKED_AT else {**before, "adapters": {"porch-gps": False}})
    # it only goes up, also from one look to the next
    (root / "remote.json").write_text(json.dumps({**now, "last_seq": ASKED_AT, "adapters": {}}))
    pi.watch_settings(root, s)
    assert json.loads(s["seen"]) == got  # and without a command nothing comes on


@pytest.mark.parametrize("gone", [True, False])
def test_a_broken_version_that_forgets_what_was_off_does_not_switch_it_on(root, monkeypatch, gone):
    """The settings also name what was chosen and drawn: without a command, those from before count as well."""
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    before = {"last_seq": ASKED_AT, "adapters": {"porch-gps": False}, "zones": {"porch-cam": []}}
    (root / "remote.json").write_text(json.dumps(before))
    real, looks = pi.look, []

    def look(service):
        looks.append(1)
        if len(looks) == 1:
            (root / "remote.json").write_text(json.dumps({"last_seq": ASKED_AT, "adapters": {"porch-cam": False}}))
        elif len(looks) == 3 and gone:
            (root / "remote.json").unlink()
        return real(service)
    monkeypatch.setattr(pi, "look", look)
    m.ask(seq=ASKED_AT)
    m.go()
    assert m.ended() == ("went_back", "not_delivered")
    after = json.loads((root / "remote.json").read_text())
    assert after["adapters"] == {"porch-gps": False, "porch-cam": False} and ("zones" in after) is gone


@pytest.mark.parametrize("gone", [True, False])
@pytest.mark.parametrize("sent", [{"porch-mic": False}, {"porch-gps": True}, {}])
def test_a_command_switches_on_only_the_sensor_that_it_names(root, monkeypatch, gone, sent):
    """The new version forgets what was off, and then a command arrives ({}: one that it rejects)."""
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    (root / "remote.json").write_text(json.dumps({"last_seq": ASKED_AT, "adapters": {"porch-gps": False}}))
    real, looks = pi.look, []

    def look(service):
        looks.append(1)
        if len(looks) == 1:
            (root / "remote.json").write_text(json.dumps({"last_seq": ASKED_AT, "adapters": {}}))
        elif len(looks) == 3:
            (root / "remote.json").write_text(json.dumps({"last_seq": ASKED_AT + 9, "adapters": sent}))
        elif len(looks) == 5 and gone:
            (root / "remote.json").unlink()
        return real(service)
    monkeypatch.setattr(pi, "look", look)
    m.ask(seq=ASKED_AT)
    m.go()
    after = json.loads((root / "remote.json").read_text())
    assert after == {"last_seq": ASKED_AT + 9, "adapters": {"porch-gps": False, **sent}}


def test_the_node_keeps_an_entry_for_each_sensor_that_was_switched(root):
    """`on_and_off` relies on it: on is said by name, and nothing is taken out."""
    n = Node(root)
    n.node.adapters = [Watcher("porch-gps", "porch")]
    for on in (False, True):
        n.tick(adapters={"porch-gps": {"enabled": on}})
        assert json.loads((root / "remote.json").read_text())["adapters"]["porch-gps"] is on


def test_what_is_remembered_of_the_settings_during_a_trial(root, monkeypatch):
    m = Machine(root, monkeypatch)
    notes, real = [], pi.note
    monkeypatch.setattr(pi, "note", lambda root, s, **k: notes.append(k) or real(root, s, **k))
    text = (root / "remote.json").read_text()
    s = {"from": OLD, "to": NEW, "seq": 8, "state": "trying", "settings": text}
    pi.watch_settings(root, s)
    assert not notes  # nothing new, nothing written
    for odd in ("damaged", "[]", ""):
        (root / "remote.json").write_text(odd)
        pi.watch_settings(root, s)
    (root / "remote.json").unlink()
    pi.watch_settings(root, s)
    assert not notes and pi.settings_before(root, text) == json.dumps(json.loads(text), sort_keys=True).encode()
    # there were none before, and the new version got the first ones
    first = {"last_seq": 9, "adapters": {"porch-gps": False}}
    (root / "remote.json").write_text(json.dumps(first))
    s.update(settings=None, seq=1)
    pi.watch_settings(root, s)
    pi.watch_settings(root, s)
    assert len(notes) == 1 and pi.settings_before(root, None, s["seen"]) is None
    (root / "remote.json").unlink()
    assert json.loads(pi.settings_before(root, None, s["seen"])) == first
    assert pi.settings_before(root, None) is None
    # a journal without a number, and a disk that takes nothing: this process remembers it anyway
    s = {"from": OLD, "to": NEW, "state": "trying", "settings": text}
    (root / "remote.json").write_text(json.dumps(first))
    disk(monkeypatch, root, "full")
    pi.watch_settings(root, s)
    assert json.loads(s["seen"])["adapters"] == {"porch-cam": False, "porch-gps": False} and m.running == OLD


@pytest.mark.parametrize("text", [
    "", "[]", "{", '{"from": "src-0000000000aa"}',
    json.dumps({"from": OLD, "to": "../../x", "state": "trying"}),
    json.dumps({"from": "v1", "to": NEW, "state": "asked"}),
    json.dumps({"from": OLD, "to": OLD, "state": "asked"}), json.dumps({"from": OLD, "to": NEW, "state": "new"}),
    json.dumps({"from": OLD, "to": NEW, "state": "done"}), json.dumps({"from": 1, "to": NEW, "state": "asked"})])
def test_a_journal_that_says_nothing_changes_nothing(root, monkeypatch, text):
    m = Machine(root, monkeypatch)
    (root / pi.SWITCH).write_text(text)
    assert pi.last_switch(root) is None or "done" in text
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


def run_until(m, line, only=None, then=None):
    """Run the switch and kill it (or do `then`) before the given line of the installer (`only`: of that function) is
    reached. False if it ended before."""
    count, visits = 0, {}

    def trace(frame, event, arg):
        nonlocal count
        if frame.f_code.co_filename != pi.__file__:
            return None
        if event == "line" and only in (None, frame.f_code.co_name):
            here = frame.f_code.co_name, frame.f_lineno
            visits[here] = visits.get(here, 0) + 1
            count += visits[here] <= 3  # a loop that waits does the same each time
            if count == line and visits[here] <= 3:
                if then is None:
                    raise Killed
                then()
        return trace
    before = sys.gettrace()
    sys.settrace(trace)
    try:
        with contextlib.suppress(*((OSError, ValueError) if then else ())):
            m.go()
        return then is not None and count >= line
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
@pytest.mark.parametrize("slot", ["staged", "previous"])
def test_a_switch_that_is_cut_off_at_any_line_goes_on_and_ends_well(root, monkeypatch, does, power, slot, tmp_path):
    fresh, ends = tmp_path / "fresh", set()
    if slot == "previous":  # back to the version before
        (root / "staged").rename(root / "previous")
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
            if power:
                m.reboot()
                assert m.running == pi.selected(root, "current")
            m.go()
            if slot == "staged":
                m.check(events)
        links = [pi.selected(root, name) for name in ("current", "previous")]
        assert slot == "staged" or links == ([NEW, OLD] if m.ended()[0] == "done" else [OLD, NEW]), line
        ends.add(m.ended())
        if not cut:
            break
    good = ("done", None) if does == "works" else ("went_back", "not_started")
    assert m.ended() == good
    # after a reboot, or a kill just before the trial or after it, nothing says how the try went: the safe way is back
    assert good in ends and ends <= {good, ("went_back", "interrupted")}
    assert line > 100  # it was cut off at that many places


def told(name="SIGTERM"):
    """The signal reaches the process at this line: it dies, or its handler runs, or it does not care."""
    handler = signal.getsignal(getattr(signal, name))
    if handler in (signal.SIG_DFL, signal.default_int_handler):
        raise Killed
    handler(getattr(signal, name), None)


@pytest.fixture
def signals():
    before = {name: signal.getsignal(getattr(signal, name)) for name in pi.SIGNALS}
    yield before
    for name, handler in before.items():
        signal.signal(getattr(signal, name), handler)


@pytest.mark.parametrize("does", ["works", "crashes", "silent"])
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_switch_that_is_told_to_stop_at_any_line_leaves_the_node_running(
        root, monkeypatch, does, name, tmp_path, signals):
    """systemd counts that as a clean end, so nothing but the node itself starts the second unit again."""
    fresh, line, ends = tmp_path / "fresh", 0, set()
    shutil.copytree(root, fresh, symlinks=True)
    while True:
        line += 1
        shutil.rmtree(root)
        shutil.copytree(fresh, root, symlinks=True)
        m = Machine(root, monkeypatch, **{NEW: does})
        m.ask()
        try:
            over = not run_until(m, line, then=lambda: told(name))
        except pi.Stopped:
            over = False
        for one, handler in signals.items():
            signal.signal(getattr(signal, one), handler)
        state = pi.journal(root)["state"]
        assert m.running == (NEW if state in ("delivered", "done") else OLD), line
        assert pi.on_trial(root) in (None, m.running), line
        if not over:
            m.go()  # as the node asks for it
        m.check()
        ends.add(m.ended())
        if over:
            break
    good = ("done", None) if does == "works" else ("went_back", "not_started" if does == "crashes" else "not_delivered")
    assert m.ended() == good and ends <= {good, ("went_back", "interrupted")} and line > 100


def test_what_is_done_when_the_switch_is_told_to_stop(root, monkeypatch, signals):
    m = Machine(root, monkeypatch, **{NEW: "silent"})

    def order(**journal):
        m.ask(**journal)
        m.calls.clear()
        pi.hand_over(root, "x")
        return [c for c in m.calls]
    for state in ("asked", "done", "went_back"):  # there is nothing to do
        assert order(state=state) == [] and pi.journal(root)["state"] == state
    # systemd ends this unit first if it is the one that is stopped, so nobody waits for it here
    assert order(state="delivered") == [("--no-block", "start", "x")] and pi.journal(root)["state"] == "delivered"
    pi.trial_file(root).write_text(f"boot-1 {NEW}")
    assert order(state="trying") == [("--no-block", "restart", "x")]
    assert m.ended() == ("returning", "interrupted") and pi.on_trial(root) is None
    assert order(state="returning", reason="not_delivered") and m.ended() == ("returning", "not_delivered")
    # what was found out before stays the reason, also if the disk did not take it
    pi.trial_file(root).write_text("boot-1 ended not_started")
    assert order(state="trying") and m.ended() == ("returning", "not_started")
    with monkeypatch.context() as broken:
        m.ask(state="trying")
        pi.trial_file(root).write_text(f"boot-1 {NEW}")
        disk(broken, root, "read-only")
        m.calls.clear()
        pi.hand_over(root, "x")
        assert m.calls == [("--no-block", "restart", "x")] and pi.on_trial(root) is None and m.running == OLD
    m.failing = {"restart"}  # the machine shuts down
    order(state="trying")
    # the first signal ends it, and no other can cut off what is still done
    signal.signal(signal.SIGHUP, pi.stop_now)
    with pytest.raises(pi.Stopped):
        pi.stop_now(15, None)
    assert {signal.getsignal(getattr(signal, name)) for name in pi.SIGNALS} == {pi.told_already}


def test_a_command_that_is_cut_off_while_it_ends_a_switch_leaves_the_node_running(root, monkeypatch, signals):
    m = Machine(root, monkeypatch)
    m.ask(state="trying", tries=1)
    pi.trial_file(root).write_text(f"boot-1 {NEW}")
    m.running = NEW
    monkeypatch.setattr(pi, "forget_crashes", lambda root: told("SIGHUP"))  # the terminal is closed
    with pytest.raises(pi.Stopped):
        pi.settle(root, "x")
    assert m.running == OLD and m.starts == [OLD]
    assert {name: signal.getsignal(getattr(signal, name)) for name in pi.SIGNALS} == signals


def test_after_the_second_interruption_the_old_version_comes_back(root, monkeypatch, tmp_path):
    """Cut off again and again at the same place: never without a version, and an end."""
    fresh = tmp_path / "fresh"
    shutil.copytree(root, fresh, symlinks=True)
    ends = set()
    for line in range(1, 120, 2):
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


@pytest.mark.parametrize("moved", [False, True])
def test_a_confirmed_version_stays_although_the_end_was_cut_off_often(root, monkeypatch, moved):
    m = Machine(root, monkeypatch)
    m.ask(state="delivered", tries=2)
    if moved:
        pi.point(root, "current", NEW)
    m.running = NEW
    m.go()
    assert m.ended() == ("done", None) and not m.starts
    m.check()


@pytest.mark.parametrize("does, ended", [("works", ("done", None)), ("crashes", ("went_back", "not_started"))])
def test_a_reboot_before_a_confirmed_version_was_kept_tries_it_again(root, monkeypatch, does, ended):
    m = Machine(root, monkeypatch, **{NEW: does})
    m.ask(state="delivered", tries=2)
    m.go()  # the machine has started the one before
    assert m.ended() == ended and m.starts[0] == NEW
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
    assert m.ended() == ("went_back", "not_started")
    m.check()


def disk(monkeypatch, root, kind):
    """The disk of the node takes no writes from now on; its directory in memory does."""
    def refuses(owner, name, at=lambda a, k: a[0]):
        real = getattr(owner, name)

        def call(*a, **k):
            if Path(at(a, k)).is_relative_to(root):
                raise OSError(28 if kind == "full" else 30, kind)
            return real(*a, **k)
        monkeypatch.setattr(owner, name, call)
    refuses(pi.tempfile, "NamedTemporaryFile", lambda a, k: k["dir"])
    for name in ("symlink_to", "touch", "write_text", "write_bytes") + (("replace", "unlink") if kind == "read-only"
                                                                        else ()):
        refuses(Path, name)


@pytest.mark.parametrize("kind", ["full", "read-only"])
@pytest.mark.parametrize("does", ["works", "crashes", "silent"])
def test_a_disk_that_refuses_from_any_line_on_leaves_a_version_running(root, monkeypatch, tmp_path, does, kind):
    fresh, line, seen = tmp_path / "fresh", 0, set()
    shutil.copytree(root, fresh, symlinks=True)
    while line < 2000:
        line += 1
        shutil.rmtree(root)
        shutil.copytree(fresh, root, symlinks=True)
        with monkeypatch.context() as here:
            m = Machine(root, here, **{NEW: does})
            m.ask()
            with here.context() as broken:
                over = not run_until(m, line, then=lambda: disk(broken, root, kind))
                starts = len(m.starts)
                for _ in range(3):  # as systemd starts the second unit again
                    with contextlib.suppress(OSError, ValueError):
                        m.go()
                kept = pi.journal(root)["state"] in ("delivered", "done")
                assert m.running == (NEW if kept else OLD), line
                assert does == "works" or not kept
                assert len(m.starts) <= starts + 1, line  # it is left alone then
                m.reboot()
                assert m.running == pi.selected(root, "current"), line
                with contextlib.suppress(OSError, ValueError):
                    m.go()
                assert m.running in ((OLD, NEW) if kept else (OLD,)), line
            m.go()  # there is room again
            assert m.ended()[0] in ("done", "went_back"), line
            assert m.running == pi.selected(root, "current") and m.running == (NEW if m.ended()[0] == "done" else OLD)
            seen.add(m.ended())
        if over:
            break
    assert over and line > 100 and ("went_back", "refused") not in seen
    assert (("done", None) in seen) is (does == "works")


@pytest.mark.parametrize("name, fault", [
    *((name, fault) for name in ("undo_settings", "settings_before", "forget_crashes")
      for fault in (TypeError, RecursionError, sqlite3.DatabaseError, OSError)), ("end_trial", OSError)])
def test_whatever_goes_wrong_on_the_way_back_the_old_version_runs(root, monkeypatch, name, fault):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    m.ask()

    def fails(*a):
        if m.starts:
            raise fault("odd")
    real = getattr(pi, name)
    monkeypatch.setattr(pi, name, lambda *a: fails(*a) or real(*a))
    for _ in range(3):
        with contextlib.suppress(OSError):
            m.go()
    assert m.running == OLD and m.starts.count(NEW) == 1 and pi.on_trial(root) is None


@pytest.mark.parametrize("since", ["before", "during"])
@pytest.mark.parametrize("what", ['"9"', "null", "[]", "-1", "1e400", '{"a": 1}'])
def test_a_number_that_is_none_does_not_stop_the_way_back(root, monkeypatch, what, since):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    boot = m.boot
    text = json.dumps({"last_seq": "?", "adapters": {"porch-gps": False}, "options": {"porch-gps": CHOICE}})
    (root / "remote.json").write_text(text.replace('"?"', what if since == "before" else "7"))

    def boots():
        boot()
        if m.starts == [NEW]:
            (root / "remote.json").write_text(text.replace('"?"', what))
    m.boot = boots
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.running == OLD
    assert json.loads((root / "remote.json").read_text())["adapters"] == {"porch-gps": False}


def test_a_sensor_that_a_person_switched_off_meanwhile_stays_off(root, monkeypatch):
    """In the file itself, so without the number of a command."""
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    boot = m.boot

    def edited():
        boot()
        if m.starts == [NEW]:
            state = json.loads((root / "remote.json").read_text())
            state["adapters"]["porch-gps"] = False
            (root / "remote.json").write_text(json.dumps(state))
    m.boot = edited
    m.ask()
    m.go()
    state = json.loads((root / "remote.json").read_text())
    assert state == {"last_seq": 7, "adapters": {"porch-cam": False, "porch-gps": False},
                     "options": {"porch-gps": CHOICE}}


def test_what_broke_a_switch_off_is_in_the_log(root, monkeypatch, capsys):
    m = Machine(root, monkeypatch)
    monkeypatch.setattr(pi, "newest_event", lambda root: 1 / 0)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.running == OLD
    assert f"The switch to {NEW} broke off: ZeroDivisionError" in capsys.readouterr().err


def test_a_version_that_dies_with_the_first_confirmation_is_not_kept(root, monkeypatch):
    m = Machine(root, monkeypatch)
    real = pi.confirmed_after

    def then_dead(*a):
        got = real(*a)
        if got and m.running == NEW:
            m.running = None
        return got
    monkeypatch.setattr(pi, "confirmed_after", then_dead)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.running == OLD
    m.check()


@pytest.mark.parametrize("after, again, ended", [
    (10, False, ("went_back", "not_started")), (10, True, ("went_back", "not_started")),
    (pi.STEADY_S + 10, False, ("done", None))])
def test_the_same_process_has_to_stay_up_for_a_while(root, monkeypatch, after, again, ended):
    """`again`: systemd has started it again before the next look."""
    m = Machine(root, monkeypatch)
    sleep = m.sleep

    def dies(seconds):
        sleep(seconds)
        if m.starts == [NEW] and m.mono - 1000 >= after:
            m.running = None
            if again:
                m.boot()
    monkeypatch.setattr(pi.time, "sleep", dies)
    m.ask()
    m.go()
    assert m.ended() == ended


def test_events_of_another_version_prove_nothing(root, monkeypatch):
    """If the program does not see that a version is on trial, it starts the old one, which delivers."""
    m = Machine(root, monkeypatch)
    boot = pi.on_trial
    monkeypatch.setattr(pi, "on_trial", lambda root: None if sys._getframe(1).f_code.co_name == "boot" else boot(root))
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.running == OLD


@pytest.mark.parametrize("spoil", [
    lambda r: release(r, NEW, state_format=pi.STATE_FORMAT + 1),
    lambda r: (r / "releases" / NEW / pi.SOFTWARE).write_text("damaged")])
@pytest.mark.parametrize("tries, on", [(0, False), (1, True)])
def test_what_lies_there_is_checked_again_before_each_start(root, monkeypatch, spoil, tries, on):
    m = Machine(root, monkeypatch)
    m.ask(state="trying", tries=tries)
    if on:  # the second unit was cut off while the new one ran
        pi.trial_file(root).write_text(f"boot-1 {NEW}")
        m.running = NEW
    spoil(root)
    m.go()
    assert m.ended() == ("went_back", "refused") and NEW not in m.starts and m.running == OLD


def test_a_queue_that_is_set_aside_during_the_trial_proves_nothing(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    sleep = m.sleep

    def damaged(seconds):
        sleep(seconds)
        if m.running == NEW and not (root / "spool.db.damaged-1").exists():
            (root / "spool.db").rename(root / "spool.db.damaged-1")
            m.spool("CREATE TABLE spool(seq INTEGER PRIMARY KEY AUTOINCREMENT, sent INTEGER, published_at REAL, "
                    "outcome TEXT)")
            for _ in range(20):
                m.spool("INSERT INTO spool(sent, outcome) VALUES (1, 'accepted')")
    monkeypatch.setattr(pi.time, "sleep", damaged)
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "not_delivered") and m.running == OLD and m.mono < 1100


def test_a_version_on_trial_is_started_by_its_own_installer(root, monkeypatch, tmp_path):
    ran = []

    def execve(program, words, env):
        ran.append(words)
        raise Killed
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(pi.os, "execve", execve)
    monkeypatch.setattr(pi, "validate", lambda *a, **k: None)
    args = pi.parser().parse_intermixed_args(["run", "--node", "porch"])

    def started():
        monkeypatch.setattr(pi.os, "chdir", lambda where: None)
        with pytest.raises(Killed):
            pi.install(args)
        return ran.pop()
    own = root / "releases" / NEW / "scripts/pi_install.py"
    assert started()[2:4] == ["-m", "signalweave_edge.main"]
    (root / pi.SWITCH).write_text(json.dumps({"from": OLD, "to": NEW, "state": "trying", "tries": 1}))
    pi.trial_file(root).write_text(f"{pi.this_boot()} {NEW}")
    assert started()[1:] == ["-I", str(own), "run", "--node", "porch"]
    monkeypatch.setattr(pi, "__file__", str(own))  # and that one starts itself
    assert started()[2:4] == ["-m", "signalweave_edge.main"]
    assert (root / pi.STARTED).read_text() == pi.fingerprint(root, NEW)
    # a file that says anything else changes nothing, nor does one after the switch is over
    for text in ("", NEW, f"another-boot {NEW}", f"{pi.this_boot()} {THIRD}", f"{pi.this_boot()} ended not_started"):
        pi.trial_file(root).write_text(text)
        assert pi.on_trial(root) is None
    pi.trial_file(root).write_text(f"{pi.this_boot()} {NEW}")
    for state in ("asked", "returning", "went_back", "done"):
        (root / pi.SWITCH).write_text(json.dumps({"from": OLD, "to": NEW, "state": state}))
        assert pi.on_trial(root) is None
    # and a disk that takes no writes does not keep a node from starting
    disk(monkeypatch, root, "read-only")
    assert started()[2:4] == ["-m", "signalweave_edge.main"]


def test_what_an_earlier_switch_left_in_memory_is_not_taken_for_this_one(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask()
    pi.trial_file(root).write_text("boot-1 ended not_started")
    real, notes = pi.note, []

    def cut(root, s, **changes):
        real(root, s, **changes)
        notes.append(changes)
        if len(notes) == 1:
            raise Killed
    monkeypatch.setattr(pi, "note", cut)
    with pytest.raises(Killed):
        m.go()
    m.go()
    assert m.ended() == ("went_back", "interrupted") and not m.starts


@pytest.mark.parametrize("text, why", [
    ("boot-1 ended not_delivered", "not_delivered"), ("boot-0 ended not_delivered", "interrupted"),
    ("boot-1 began not_delivered", "interrupted"), ("boot-1 ended badly", "interrupted"), ("junk", "interrupted"),
    (f"boot-1 {NEW}", "interrupted"), (None, "interrupted")])
def test_why_a_try_ended_is_remembered_until_a_reboot(root, monkeypatch, text, why):
    Machine(root, monkeypatch)
    if text:
        pi.trial_file(root).write_text(text)
    assert pi.why_ended(root) == why


def test_the_reason_is_told_although_the_disk_was_full(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    boot = m.boot
    m.ask()
    with monkeypatch.context() as broken:
        def full():
            boot()
            if m.starts == [NEW]:
                disk(broken, root, "full")
        m.boot = full
        with pytest.raises(OSError):
            m.go()
    assert pi.journal(root)["state"] == "trying" and m.running == OLD
    m.go()
    assert m.ended() == ("went_back", "not_started")
    assert m.starts == [NEW, OLD, OLD]  # once more, now that its settings can be put back
    m.check()


def test_a_reboot_on_the_way_back_keeps_the_reason(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "crashes"})
    m.ask()
    real = pi.forget_crashes

    def cut(root):
        if m.starts:
            raise Killed
        real(root)
    monkeypatch.setattr(pi, "forget_crashes", cut)
    with pytest.raises(Killed):
        m.go()
    monkeypatch.setattr(pi, "forget_crashes", real)
    m.reboot()
    m.go()
    assert m.ended() == ("went_back", "not_started") and m.running == OLD


def test_a_version_that_cannot_be_stopped_is_not_said_to_be_gone(root, monkeypatch):
    m = Machine(root, monkeypatch, **{NEW: "silent"})
    m.ask()
    boot = m.boot

    def then_stuck():
        boot()
        m.failing = {"stop"}
    m.boot = then_stuck
    for _ in range(3):
        with pytest.raises(ValueError, match="still runs"):
            m.go()
        assert m.running == NEW and pi.journal(root)["state"] == "returning"
    m.boot, m.failing = boot, set()
    m.go()
    assert m.ended() == ("went_back", "not_delivered") and m.running == OLD


def test_a_try_that_cannot_be_counted_ends_with_the_old_version(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask(state="trying", tries=1)
    pi.trial_file(root).write_text(f"boot-1 {NEW}")
    m.running = NEW
    with monkeypatch.context() as broken:
        disk(broken, root, "full")
        for _ in range(3):
            with pytest.raises(OSError):
                m.go()
            assert m.running == OLD and m.starts == [OLD]


def test_a_node_that_runs_is_not_stopped_for_what_the_disk_refuses(root, monkeypatch):
    """After a reboot the old version runs, with a choice that the new one gave up."""
    m = Machine(root, monkeypatch)
    was = (root / "remote.json").read_text()
    state = json.loads(was)
    state["options"]["porch-gps"]["state"] = "fallback"
    m.ask(state="returning", tries=1, reason="not_started", settings=was)
    (root / "remote.json").write_text(json.dumps(state))
    with monkeypatch.context() as broken:
        disk(broken, root, "full")
        with pytest.raises(OSError):
            m.go()
    assert not m.starts and m.running == OLD
    m.go()
    assert m.starts == [OLD] and json.loads((root / "remote.json").read_text()) == json.loads(was)
    assert m.ended() == ("went_back", "not_started") and not (root / "remote.json.room").exists()


def test_a_confirmed_version_that_is_tried_again_has_all_its_tries(root, monkeypatch):
    m = Machine(root, monkeypatch)
    m.ask(state="delivered", tries=2)
    boot = m.boot

    def cut():
        boot()
        raise Killed
    m.boot = cut
    with pytest.raises(Killed):
        m.go()
    m.boot = boot
    m.go()
    assert m.ended() == ("done", None)


@pytest.mark.parametrize("runs, ended", [(NEW, ("done", None)), (OLD, ("went_back", "interrupted"))])
def test_a_command_keeps_a_confirmed_version_if_it_is_what_runs(root, monkeypatch, runs, ended):
    m = Machine(root, monkeypatch)
    m.ask(state="delivered", tries=1)
    m.running = runs
    pi.settle(root, "x")
    assert m.ended() == ended and m.running == pi.selected(root, "current") == runs and not m.starts


@pytest.mark.parametrize("answers, looks, waited", [
    ([("active", "1", None)] * 3 + [("active", "1", NEW)], 4, 6), ([("activating", "", None)], 1, 0),
    ([("", "", None)], 1, 0), ([("active", "1", None)] * 99, 31, 60)])
def test_it_waits_until_it_is_clear_which_version_runs(monkeypatch, answers, looks, waited):
    now, left = [0.0], list(answers)
    monkeypatch.setattr(pi.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(pi.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(pi, "look", lambda service: left.pop(0))
    pi.known("x")
    assert (len(answers) - len(left), now[0]) == (looks, waited)


def test_which_version_a_process_is():
    with subprocess.Popen(["sleep", "60"], env={**os.environ, "PYTHONPATH": f"/x/releases/{NEW}/apps/edge:/y"}) as p, \
            subprocess.Popen(["sleep", "60"], env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}) as other:
        due = time.monotonic() + 10
        while pi.version_of(p.pid) != NEW and time.monotonic() < due:  # between fork and exec it is a copy of this one
            time.sleep(0.01)
        assert pi.version_of(p.pid) == NEW and pi.version_of(str(other.pid)) is None
        p.kill(), other.kill()
    assert pi.version_of("0") is None and pi.version_of("junk") is None


def test_an_account_without_a_directory_in_memory_is_refused(root, monkeypatch):
    m = Machine(root, monkeypatch)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root / "nothing"))
    m.ask()
    m.go()
    assert m.ended() == ("went_back", "refused") and not m.starts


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
    ({"last_seq": 7}, "gone", {"last_seq": 7}),  # it was lost, and every "off" with it
    ({"last_seq": 7}, None, None),  # the node then leaves its real sensors off
    ({"last_seq": 7, "options": {"a": CHOICE}}, {"last_seq": 7, "options": {"a": {**CHOICE, "state": "kept"}}},
     {"last_seq": 7, "options": {"a": {**CHOICE, "state": "kept"}}}),  # it has worked
    ({"options": {"a": {**CHOICE, "state": "kept"}}}, {"options": {"a": {**CHOICE, "state": "fallback"}}},
     {"options": {"a": {**CHOICE, "state": "kept"}}}),
    ({"options": {"a": CHOICE}}, {"options": {"a": {**CHOICE, "state": "kept", "runs": 2}}},
     {"options": {"a": {**CHOICE, "state": "kept", "runs": 2}}}),
    ({"options": {"a": {**CHOICE, "state": "kept"}}}, {"options": {"a": {**CHOICE, "state": "kept", "runs": 2}}},
     {"options": {"a": {**CHOICE, "state": "kept", "runs": 2}}}),
    ({"options": {"a": {**CHOICE, "state": "kept"}}}, {"options": {"a": {**CHOICE, "runs": 2}}},
     {"options": {"a": {**CHOICE, "runs": 2}}}),
    ({"options": {"a": CHOICE}}, {"options": {"a": {**CHOICE, "runs": 2}}}, {"options": {"a": CHOICE}}),
    ({"adapters": {"a": True}}, {"adapters": {"a": False}}, {"adapters": {"a": False}}),
    ({"adapters": {"a": False}}, {"adapters": {}}, {"adapters": {"a": False}}),  # only a command switches it on
    ({"last_seq": 7, "adapters": {"a": False, "b": True}}, {"last_seq": 7, "adapters": {"a": True, "c": False}},
     {"last_seq": 7, "adapters": {"a": False, "c": False}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 8}, {"last_seq": 8, "adapters": {"a": False}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 8, "adapters": {"b": False}},  # it was for another sensor
     {"last_seq": 8, "adapters": {"a": False, "b": False}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 8, "adapters": {"a": 1}},
     {"last_seq": 8, "adapters": {"a": False}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 86400, "adapters": {"a": True}},
     {"last_seq": 86400, "adapters": {"a": True}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 86401, "adapters": {"a": True}},
     {"last_seq": 86401, "adapters": {"a": False}}),
    ({"last_seq": 7, "adapters": {"a": False}}, {"last_seq": 7, "adapters": [1]}, {"last_seq": 7, "adapters": [1]}),
    ({"adapters": {}}, {"last_seq": 1, "adapters": {"a": False}},  # the first command ever
     {"last_seq": 1, "adapters": {"a": False}}),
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
    if now == "gone":
        (root / "remote.json").unlink()
    got = pi.settings_before(root, before and json.dumps(before))
    assert (now if got is None else json.loads(got)) == after
    if now == "gone":
        (root / "remote.json.unreadable").write_text("")
        assert pi.settings_before(root, json.dumps(before)) is None


def test_a_full_disk_does_not_keep_the_node_from_running(root, monkeypatch, capsys):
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
    assert "as before the switch: OSError" in capsys.readouterr().err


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
    if state == "trying" and link == OLD:
        pi.trial_file(root).write_text(f"boot-1 {NEW}")
        m.running = NEW
    pi.settle(root, "x")
    assert pi.selected(root, "current") == current and m.ended() == ended and pi.on_trial(root) is None
    assert m.running in (current, None)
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
    release(root, THIRD, state_format=pi.STATE_FORMAT + 1)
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


def test_a_node_takes_lines_and_a_switch(root):
    from test_lines import Rig
    rig = Rig()
    rig.node.software = Software(root, "n", active=OLD, start=lambda node: True)
    assert rig.push({"lines": {"cam": LINES}}, 5)[0] == ("applied", None)
    assert rig.push({"release": {"from": OLD, "to": NEW}}, 6)[0] == ("applied", None)
    assert rig.state.lines == {"cam": LINES} and pi.journal(root)["seq"] == 6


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


def test_each_file_is_whole_on_the_disk_before_the_next_one_begins(root, monkeypatch):
    """What a power cut can tell: the installer before the journal, each written, then named, then the name kept."""
    did, sync, name = [], os.fsync, os.replace

    def fsync(fd):
        there = os.readlink(f"/proc/self/fd/{fd}")
        did.append("names" if os.path.isdir(there) else os.fstat(fd).st_size)
        sync(fd)

    def replace(old, new):
        did.append(Path(new).name)
        name(old, new)
    s = Software(root, "porch", active=OLD, start=lambda n: True)
    opened = len(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    assert s.ask({"from": OLD, "to": NEW}, 5) is None
    monkeypatch.undo()
    assert did == [(root / "switcher.py").stat().st_size, "switcher.py", "names",
                   (root / "switch.json").stat().st_size, "switch.json", "names"]
    assert len(os.listdir("/proc/self/fd")) == opened


def test_a_file_that_could_not_be_written_leaves_nothing_behind(root, monkeypatch):
    s = Software(root, "porch", active=OLD, start=lambda n: True)
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
    assert s.ask({"from": OLD, "to": NEW}, 5) == "failed"
    assert not list(root.glob(".switch-*")) and not (root / "switch.json").exists()


def test_only_a_switch_that_has_not_begun_is_given_up(root):
    s = Software(root, "porch", active=OLD, start=lambda n: False)
    s._give_up()  # it is over, and its file is gone
    assert not (root / "switch.json").exists()
    text = json.dumps({"from": OLD, "to": NEW, "seq": 1, "state": "trying"})
    (root / "switch.json").write_text(text)  # it began between the look and the lock
    s._give_up()
    assert (root / "switch.json").read_text() == text


def test_an_installer_that_is_damaged_does_not_begin_a_switch(root):
    n = Node(root)
    (root / "releases" / OLD / "scripts/pi_install.py").write_text("def broken(")
    assert n.ask() == ("rejected", "failed") and not n.started
    assert not (root / "switch.json").exists() and not (root / "switcher.py").exists()
    for record in ("{}", "damaged", "[]"):
        (root / "releases" / OLD / "runtime.json").write_text(record)
        assert n.ask()[0] == "rejected"


def test_a_unit_that_starts_and_never_begins_ends_the_switch(root):
    import fcntl
    n = Node(root)
    assert n.ask() == ("applied", None)
    n.tick(GIVE_UP_S - AGAIN_S)
    assert n.software.report()["last_switch"] == "trying"
    with (root / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # it checks the versions, which takes long
        n.tick(AGAIN_S + 1)
        assert n.software.report()["last_switch"] == "trying"
    n.tick(AGAIN_S)
    assert n.software.report()["last_switch"] == "went_back" and n.software.report()["reason"] == "refused"
    # the next one has its own time
    assert n.ask() == ("applied", None)
    n.tick(AGAIN_S)
    assert n.software.report()["last_switch"] == "trying"


def test_a_unit_that_never_begins_has_five_minutes(root):
    n = Node(root)
    assert n.ask() == ("applied", None)
    n.software.nudge()
    for _ in range(4):
        n.tick(60)
    assert n.software.report()["last_switch"] == "trying"
    n.tick(60)
    assert n.software.report()["last_switch"] == "went_back"


def test_a_unit_that_does_not_start_ends_the_switch(root):
    n = Node(root, starts=False)
    assert n.ask() == ("applied", None)
    for _ in range(5):  # systemd may only have been busy
        assert n.software.report()["last_switch"] == "trying"
        n.tick(AGAIN_S)
    got = n.software.report()
    assert (got["last_switch"], got["reason"], got["last_to"]) == ("went_back", "refused", NEW)
    n.tick(AGAIN_S)
    assert len(n.started) == 6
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
    assert validate_settings({"release": value, "lines": {"porch-cam": LINES}}) is not None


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


def test_a_report_of_versions_is_a_record_about_the_node_in_every_list():
    from signalweave_core import cameras, checklist, nodecare, service
    for listed in (cameras.OPERATING, cameras.OPERATOR_TYPES, service.SUPERVISOR_TYPES, service.OPERATING_TYPES,
                   nodecare._NODE_ONLY):
        assert "node.software" in listed
    assert "node.software" not in checklist.READINGS and "'node.software'" in service.NO_READING
    assert service.RETENTION_CAP["node.software"] == service.RETENTION_CAP["sensor.option"] == "short"
    # beside it, what a camera says of its view is made from the picture: it goes with the consent, and is no reading
    assert "sensor.view" in cameras.OPERATING and "sensor.view" in cameras.OPERATOR_TYPES
    assert "sensor.view" not in service.OPERATING_TYPES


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


def test_a_node_that_starts_without_its_versions_is_not_offered_a_switch(core, app):
    def status(boot, seq=1):
        return put(core, kind="node.status", remote_settings=True, commands_refused=0, boot=boot, seq=seq)
    put(core, boot=1, seq=1)
    status(1)
    assert core.node_software()[0]["switchable"] is True
    status(1, 2)
    assert core.node_software()[0]["staged"] == NEW
    status(2)  # installed anew without --remote-updates
    got = core.node_software()[0]
    assert got["switchable"] is None and got["active"] is None and got["reported"] is None
    assert push(client(app, "admin"), password=PW).status_code == 422
    put(core, boot=2, seq=1)  # its report was only late
    assert core.node_software()[0]["switchable"] is True
    status(2, 2)
    assert core.node_software()[0]["switchable"] is True
    put(core, boot=3, seq=1, staged=None)  # another start, and it says its versions first
    assert core.node_software()[0]["switchable"] is True and core.node_software()[0]["staged"] is None
    put(core, kind="node.status", remote_settings=True, commands_refused=0)  # a node that gives no run proves nothing
    assert core.node_software()[0]["switchable"] is True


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


def test_lines_and_a_switch_wait_side_by_side_and_an_off_ends_only_the_switch(core):
    now = datetime.now(timezone.utc)
    put(core, now)
    core.queue_command("porch", {"lines": {"porch-cam": LINES}}, now, "ann")
    core.queue_command("porch", {"release": {"from": OLD, "to": NEW}}, now, "ann")
    records = [d for _, k, d in core.audit_log() if k == "node.command.queued"]
    assert [r["lines"] for r in records if "lines" in r] == [{"porch-cam": ["Gate"]}]
    assert [r["release"] for r in records if "release" in r] == [{"from": OLD, "to": NEW}]
    assert core.pending_touches("porch", {"release": {}}) and core.pending_touches("porch", {"lines": {"porch-cam": 0}})
    core.queue_command("porch", {"adapters": {"porch-gps": {"enabled": False}}}, now, "ann")
    assert not core.pending_touches("porch", {"release": {}})
    assert core.commanded_settings("porch", ("pending",))["lines"] == {"porch-cam": LINES}


@pytest.mark.parametrize("state, code", [("pending", "not_applied"), ("applied", "version")])
def test_a_switch_has_no_revert_and_the_history_does_not_say_that_nothing_was_known(core, state, code):
    now = datetime.now(timezone.utc)
    put(core, now)
    seq = core.queue_command("porch", {"release": {"from": OLD, "to": NEW}}, now, "ann")
    core.db.execute("UPDATE node_commands SET state=? WHERE seq=?", (state, seq))
    core.db.commit()
    (said,) = core.commands()
    assert (said["revertable"], said["no_previous"]) == (False, False) and core.revert_blocker("porch", seq) == code
    with pytest.raises(Unrevertable) as refused:
        core.replaced_by("porch", seq)
    assert refused.value.code == "version" and "under Versions" in str(refused.value)
    other = core.queue_command("porch", {"adapters": {"porch-cam": {"enabled": True}}}, now, "ann")
    assert next(c for c in core.commands() if c["seq"] == other)["no_previous"] is True


def test_a_switch_that_waits_or_was_answered_leaves_no_zones_or_lines_waiting(core):
    now = datetime.now(timezone.utc)
    put(core, now)
    drawn = {"zones": {"porch-cam": ZONES}, "lines": {"porch-cam": LINES}}
    first = core.queue_command("porch", drawn, now, "ann")
    switch = core.queue_command("porch", {"release": {"from": OLD, "to": NEW}}, now, "bob")
    assert [(who, said) for who, said in core.unanswered_changes("porch", now, now) if said] == [("ann", drawn)]
    for seq, state in ((first, "applied"), (switch, "applied")):
        core.db.execute("UPDATE node_commands SET state=?, published_at=issued WHERE seq=?", (state, seq))
        core.db.commit()
    assert not core.unanswered_changes("porch", now, now)
    # what is sent while the node switches waits like any other, and is settled by a report of whichever version
    late = core.queue_command("porch", drawn, now, "ann", ttl_s=60)
    core.db.execute("UPDATE node_commands SET published_at=issued WHERE seq=?", (late,))
    core.db.commit()
    after = now + timedelta(minutes=5)
    assert core.unanswered_changes("porch", after, now) == [("ann", drawn)]
    assert not core.unanswered_changes("porch", after, after)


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


def test_with_a_second_step_a_switch_needs_a_code_that_is_right_and_new(core, app, phone):
    put(core)
    used, good = phone.code(), phone.code(1)
    assert client_with(app, used).status_code == 200  # this code signed somebody in
    for given in ({}, {"code": good}, {"password": "wrong", "code": good}):  # and that uses no code up
        r = push(phone.page, **given)
        assert r.status_code == 403 and "need" not in r.json()
    for code in (None, "", 123456, phone.code(9), used, phone.recovery[0][:-1] + "?"):
        r = push(phone.page, password=PW, **({} if code is None else {"code": code}))
        assert r.status_code == 403 and r.json()["need"] == "code", (code, r.text)
        assert "to switch the version of a node" in r.text or code
        assert not code or str(code) not in r.text
    assert not queued(core)
    r = push(phone.page, password=PW, code=good)
    assert r.status_code == 200 and queued(core) == [{"release": {"from": OLD, "to": NEW}}]
    said = json.dumps(core.audit_log())
    assert good not in said and PW not in said and "auth.code_failed" in said
    over(core, r.json()["seq"])
    assert push(phone.page, password=PW, code=good).json()["need"] == "code"  # good once
    assert len(queued(core)) == 1


def over(core, seq):
    """The node has refused that one, so that another can be asked for."""
    core.db.execute("UPDATE node_commands SET state='rejected' WHERE seq=?", (seq,))
    core.db.commit()


def test_a_recovery_code_switches_a_version_once(core, app, phone):
    put(core)
    r = push(phone.page, password=PW, code=phone.recovery[0])
    assert r.status_code == 200 and codes_left(phone) == 7
    over(core, r.json()["seq"])
    assert push(phone.page, password=PW, code=phone.recovery[0]).json()["need"] == "code"
    assert push(phone.page, password=PW, code=phone.recovery[1]).status_code == 200 and codes_left(phone) == 6


@pytest.mark.parametrize("why, status", [("gone", 409), ("trying", 409), ("waits", 409), ("off", 422), ("odd", 422),
                                         ("nobody", 404)])
def test_a_switch_that_is_refused_uses_no_code_up(core, app, phone, why, status):
    put(core, **{"trying": {"last_switch": "trying"}, "off": {"switchable": False}}.get(why, {}))
    if why == "waits":
        core.queue_command("porch", {"release": {"from": OLD, "to": NEW}}, datetime.now(timezone.utc), "ann")
    before = len(queued(core))
    to = {"gone": THIRD, "odd": "v2"}.get(why, NEW)
    for code in (phone.recovery[0], phone.code(1)):
        r = phone.page.post(f"/api/nodes/{'nobody' if why == 'nobody' else 'porch'}/settings",
                            json={"release": {"from": OLD, "to": to}, "password": PW, "code": code})
        assert r.status_code == status and "need" not in r.json(), r.text
    assert codes_left(phone) == 8 and len(queued(core)) == before
    assert client_with(app, phone.code(1)).status_code == 200


def test_a_switch_is_shut_to_a_token_of_a_tool(core, app):
    put(core)
    token = client(app, "admin").post("/api/tokens", json={"name": "tool", "view": "operator", "days": 7,
                                                           "events": True, "password": PW}).json()["token"]
    from fastapi.testclient import TestClient
    tool = TestClient(app, base_url="http://localhost",
                      headers={"x-signalweave": "1", "authorization": f"Bearer {token}"})
    assert tool.get("/api/nodes").status_code == 200
    assert tool.get("/api/nodes/software").status_code == 401
    assert push(tool, password=PW).status_code == 401 and not queued(core)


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
