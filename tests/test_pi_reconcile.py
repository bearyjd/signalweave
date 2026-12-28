"""scripts/pi_reconcile.py with a fake SSH and server: the real probe scripts run here, on a real spool in a made-up
home directory and a real core database. Nothing is reached over a network. And scripts/bench_spool.py."""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_edge.spool import Spool
from signalweave_events import make_event

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
NODE = "node-a"
pytestmark = pytest.mark.sqlite_only("the script reads core's SQLite database")


@pytest.fixture
def pr(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import pi_reconcile
    return pi_reconcile


class Site:
    """A node and a server. `run` stands for ssh and podman: it runs what they would run, here."""

    def __init__(self, tmp_path, script):
        self.script = script
        self.root = tmp_path / "home/.local/share/signalweave" / NODE
        self.root.mkdir(parents=True)
        self.home = tmp_path / "home"
        self.db = str(tmp_path / "core.db")
        self.core = CoreService(self.db)
        self.spool = Spool(str(self.root / "spool.db"))
        self.calls, self.restarted, self.count, self.down = [], 0, 0, False
        self.on_restart = lambda: self.event(started=True)

    def event(self, *, deliver=True, answer=True, started=None):
        self.count += 1
        now = datetime.now(timezone.utc)
        status = started is not None
        metadata = {"temp_c": 1.0, "raining": False}
        if status:
            metadata = {"remote_settings": False, "commands_refused": 0, "started": started, "spool_held": 0,
                        "events_lost": self.spool.losses.lost, "spool_damaged": 0, "spool_fault": "ok",
                        "instance": 1}
        e = make_event(
            sensor_id=f"{NODE}-supervisor" if status else "wx", node_id=NODE,
            event_type="node.status" if status else "weather.observation", when=now, adapter="t",
            stage="aggregate", retention_category="short", privacy_class="operational", synthetic=True,
            metadata=metadata)
        self.spool.enqueue(e)
        seq = self.spool.db.execute("SELECT seq FROM spool WHERE event_id=?", (e.event_id,)).fetchone()[0]
        self.spool.mark_published(seq)
        outcome = self.core.ingest(json.dumps(e.to_dict()), now, source_node=NODE) if deliver else "accepted"
        if answer:
            self.spool.confirm([(e.event_id, outcome)])
        return e

    def run(self, argv, data):
        self.calls.append(argv)
        if self.down:
            raise subprocess.CalledProcessError(255, argv, stderr="ssh: connect to host secret.example port 22")
        if argv[0] == "ssh":
            command = argv[-1]
            if command.startswith("systemctl"):
                assert command == f"systemctl --user restart signalweave-edge-{NODE}.service"
                self.restarted += 1
                self.on_restart()
                return ""
            assert command == f"python3 -I - {NODE}"
            return self._python(["-I", "-", NODE], data)
        assert argv[:4] == ["podman", "exec", "-i", "core"]
        return self._python(argv[5:], data)

    def _python(self, args, data):
        done = subprocess.run([sys.executable, *args], input=data, capture_output=True, text=True,
                              env={"HOME": str(self.home), "PATH": "/nowhere"}, check=False)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def link(self):
        return self.script.Link("user@pi.example", NODE, "core", db=self.db, run=self.run)

    def window(self, hours=1, **kw):
        return self.script.window(self.link(), hours * 3600, settle_s=0, gap_s=kw.pop("gap_s", 7200),
                                  sleep=lambda s: None, **kw)


@pytest.fixture
def site(tmp_path, pr):
    return Site(tmp_path, pr)


def test_everything_accounted_for(site):
    site.event(started=True)
    for _ in range(3):
        site.event()
    out = site.window()
    assert out["verdict"] == "all_accounted_for"
    assert (out["spooled"], out["accepted"], out["stored"], out["pending"], out["starts_reported"]) == (4, 4, 4, 0, 1)
    assert out["events_lost"] == 0 and out["gaps"] == 0 and out["unexplained"] == 0


def test_lost_foreign_and_rejected(site):
    site.event(started=True)
    lost = site.event(deliver=False)
    bad = site.event(deliver=False, answer=False)
    site.spool.confirm([(bad.event_id, "rejected")])  # core has no audit row for it
    site.core.ingest(json.dumps(dict(lost.to_dict(), event_id="f" * 32)), datetime.now(timezone.utc))
    out = site.window()
    text = "\n".join(out["unexplained_list"])
    assert out["verdict"] == "unexplained" and out["unexplained"] == 3
    assert f"{lost.event_id} row 2: LOST" in text and f"{bad.event_id} row 3: rejected, and core recorded" in text
    assert f"{'f' * 32} in core, never in the spool" in text


def test_a_recorded_rejection_is_explained(site):
    site.event(started=True)
    e = site.event(deliver=False, answer=False)
    d = dict(e.to_dict(), metadata={"temp_c": "text"})
    assert site.core.ingest(json.dumps(d), datetime.now(timezone.utc), source_node=NODE) == "rejected"
    site.spool.confirm([(e.event_id, "rejected")])
    out = site.window()
    assert out["verdict"] == "all_accounted_for", out
    assert out["rejected"] == 1 and sum(out["rejected_by_reason"].values()) == 1


def test_pending_and_losses_and_deletion(site):
    site.event(started=True)
    site.event(deliver=False, answer=False)
    out = site.window()
    assert out["verdict"] == "cannot_be_decided" and out["pending"] == 1
    site.spool.losses.add(lost=2)
    out = site.window()
    assert out["verdict"] == "unexplained" and out["events_lost"] == 2


def test_a_deletion_can_explain_a_missing_event(site):
    site.event(started=True)
    site.event(deliver=False)
    site.core.audit(datetime.now(timezone.utc), "data.deleted", {"by": "a"})
    out = site.window()
    assert out["verdict"] == "cannot_be_decided" and out["missing_maybe_deleted"] == 1


def test_trimmed_spool_is_never_a_pass(site):
    for _ in range(3):
        site.event()
    with site.spool.db:
        site.spool.db.execute("DELETE FROM spool WHERE seq=1")
    out = site.window()
    assert out["verdict"] == "cannot_be_decided" and out["unexplained"] == 0
    assert any("reaches back past" in why for why in out["incomplete"])


def test_old_rows_are_outside_the_window_and_gaps_are_named(site):
    old = site.event()
    with site.spool.db:
        site.spool.db.execute("UPDATE spool SET published_at=published_at-7200 WHERE event_id=?", (old.event_id,))
    site.event(started=True)
    out = site.window(gap_s=600)
    assert out["spooled"] == 1
    assert out["gaps"] == 1 and out["longest_gaps"][0][1] > 3000


def test_restarts(site):
    site.event(started=True)
    out = site.script.restarts(site.link(), 3, pause_s=0, start_timeout_s=0, settle_s=0, gap_s=7200,
                               sleep=lambda s: None)
    assert out["verdict"] == "all_accounted_for", out
    assert site.restarted == 3 and out["starts_reported"] == 3 and out["spooled"] == 3


def test_restarts_stop_when_a_start_is_not_reported(site):
    site.event(started=True)
    site.on_restart = lambda: site.event()
    out = site.script.restarts(site.link(), 3, pause_s=0, start_timeout_s=0, settle_s=0, gap_s=7200,
                               sleep=lambda s: None)
    assert site.restarted == 1 and out["verdict"] == "unexplained"
    assert "3 restarts, but core holds 0 start reports" in out["unexplained_list"][0]


def test_watch_goes_on_after_a_failed_round(site):
    site.event(started=True)
    ticks = iter(range(100))
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds
        n = next(ticks)
        site.down = n == 1
        site.event()

    out = site.script.watch(site.link(), 40, interval_s=10, settle_s=0, gap_s=7200, sleep=sleep,
                            clock=lambda: now[0])
    assert out["verdict"] == "all_accounted_for", out
    assert out["spooled"] == 4 and out["rounds_that_failed"] == 1


def test_watch_tries_its_last_round_again_and_keeps_a_waiting_row(site):
    site.event(started=True)
    site.event(deliver=False, answer=False)  # waits when the watch begins: it must not be skipped
    now, waits = [0.0], []

    def sleep(seconds):
        now[0] += seconds
        waits.append(seconds)
        site.down = len(waits) < 4  # the closing round fails twice

    out = site.script.watch(site.link(), 10, interval_s=10, settle_s=0, gap_s=7200, sleep=sleep,
                            clock=lambda: now[0])
    assert out["rounds_that_failed"] == 2 and out["pending"] == 1 and out["spooled"] == 1
    assert out["verdict"] == "cannot_be_decided"


def test_output_holds_no_address_and_nothing_is_written(site, capsys):
    site.event(started=True)
    args = ["--host", "user@secret.example", "--node", NODE, "--container", "core", "--db", site.db]
    before = sqlite3.connect(site.db).execute("SELECT count(*) FROM audit").fetchone()
    assert site.script.main([*args, "window"], run=site.run) == 0
    site.down = True
    assert site.script.main([*args, "window"], run=site.run) == 2
    said = capsys.readouterr()
    assert "secret.example" not in said.out + said.err
    assert sqlite3.connect(site.db).execute("SELECT count(*) FROM audit").fetchone() == before
    assert not site.restarted
    assert "payload" not in site.script.EDGE_PROBE


def test_names_are_checked(pr):
    for host, node, container in [("a;b", NODE, "core"), ("pi", "../x", "core"), ("pi", NODE, "-x")]:
        with pytest.raises((pr.CannotRun, ValueError)):
            pr.Link(host, node, container)


def test_bench_spool(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import bench_spool
    monkeypatch.setattr(bench_spool, "MIN_FREE", 0)
    assert bench_spool.main(["--dir", str(tmp_path), "--events", "20"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["delivering"]["lost"] == out["outage"]["lost"] == 0
    assert out["delivering"]["wal_max_bytes"] > 0 and out["outage"]["drain_s"] >= 0
    assert not os.listdir(tmp_path)
