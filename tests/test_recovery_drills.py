"""scripts/recovery_drills.py: the documented command passes, and it notices a core that loses events."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from signalweave_core.storage import SqliteStorage

pytestmark = pytest.mark.sqlite_only(reason="damages and limits SQLite files")
ROOT = Path(__file__).resolve().parents[1]
LINE = re.compile(r"(PASS|FAIL|KNOWN) +(\S+) +offered=(\d+) acknowledged=(\d+) stored=(\d+) missing=(\d+)  \S")


@pytest.fixture
def drills(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(ROOT / "scripts"), *sys.path])
    import recovery_drills
    return recovery_drills


def test_the_documented_command_runs_every_drill(tmp_path, drills):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "recovery_drills.py"), "--dir", str(tmp_path)],
                          capture_output=True, text=True, env=env, timeout=600)
    assert done.returncode == 0, done.stdout + done.stderr
    lines = [LINE.match(x).groups() for x in done.stdout.splitlines()[:-1]]
    assert [x[1] for x in lines] == list(drills.DRILLS)
    for status, name, offered, acknowledged, stored, missing in lines:
        assert missing == "0" and int(offered) > 0
        assert status == "PASS", name
        if name == "edge-spool-damaged":  # what the damaged file held stays in it
            assert int(offered) > int(acknowledged) == int(stored) > 60
        else:
            assert offered == acknowledged == stored, name
    assert not list(tmp_path.iterdir())  # the fixtures are gone


@pytest.mark.parametrize("name", ["core-full", "core-disk-full", "damaged-index", "damaged-table", "restore"])
def test_a_core_that_acknowledges_what_it_did_not_store_fails_the_drills(name, tmp_path, drills, monkeypatch, capsys):
    monkeypatch.setattr(SqliteStorage, "is_fault", lambda self, exc: False)  # every error is the event's fault
    assert drills.main(["--only", name, "--dir", str(tmp_path)]) == 1
    status, _, offered, acknowledged, _, missing = LINE.match(capsys.readouterr().out).groups()
    assert status == "FAIL"
    if name.startswith("damaged"):
        assert (offered, acknowledged, missing) == ("100", "100", "40")


@pytest.mark.parametrize("name, method", [("edge-spool-full", "_hold"), ("edge-disk-full", "_hold"),
                                          ("edge-spool-damaged", "enqueue")])
def test_a_spool_that_drops_events_without_a_word_fails_the_drills(name, method, tmp_path, drills, monkeypatch, capsys):
    real, calls = getattr(drills.Spool, method), []

    def forgetful(self, *args, **kwargs):
        calls.append(1)
        if len(calls) < 40 or len(calls) % 4:  # the first ones are from before the fault
            real(self, *args, **kwargs)
    monkeypatch.setattr(drills.Spool, method, forgetful)
    assert drills.main(["--only", name, "--dir", str(tmp_path)]) == 1
    assert capsys.readouterr().out.startswith("FAIL") and len(calls) > 60


def test_a_killed_edge_whose_spool_forgets_an_event_fails_the_drill(tmp_path, drills, monkeypatch, capsys):
    state = drills.spool_state

    def forgetful(path, look):
        committed, unsent = state(path, look)
        return committed - {max(committed)}, unsent
    monkeypatch.setattr(drills, "spool_state", forgetful)
    assert drills.main(["--only", "edge-killed", "--dir", str(tmp_path)]) == 1
    assert "the spool lost an event it had taken" in capsys.readouterr().out


def test_a_quarantine_that_empties_the_spool_fails_the_drill(tmp_path, drills, monkeypatch, capsys):
    class Emptied(drills.Spool):
        def __init__(self, path):
            super().__init__(path)
            for kept in Path(path).parent.glob("*.damaged-1"):
                kept.write_bytes(b"")
    monkeypatch.setattr(drills, "Spool", Emptied)
    assert drills.main(["--only", "edge-spool-damaged", "--dir", str(tmp_path)]) == 1
    assert "events that the damaged file still held are gone" in capsys.readouterr().out


def test_a_quarantine_that_spoils_the_payloads_fails_the_drill(tmp_path, drills, monkeypatch, capsys):
    """The ids are still there, but no payload is JSON any more."""
    class Spoiled(drills.Spool):
        def __init__(self, path):
            super().__init__(path)
            for kept in Path(path).parent.glob("*.damaged-1*"):
                kept.write_bytes(kept.read_bytes().replace(b'"event_type"', bytes(12)))
    monkeypatch.setattr(drills, "Spool", Spoiled)
    assert drills.main(["--only", "edge-spool-damaged", "--dir", str(tmp_path)]) == 1
    assert "events that the damaged file still held are gone" in capsys.readouterr().out


def test_a_quarantine_that_loses_the_journal_fails_the_drill(tmp_path, drills, monkeypatch, capsys):
    class NoJournal(drills.Spool):
        def __init__(self, path):
            super().__init__(path)
            for kept in Path(path).parent.glob("*.damaged-1-wal"):
                kept.unlink()
    monkeypatch.setattr(drills, "Spool", NoJournal)
    assert drills.main(["--only", "edge-spool-damaged", "--dir", str(tmp_path)]) == 1
    assert "events that the damaged file still held are gone" in capsys.readouterr().out


def test_a_drill_that_breaks_does_not_stop_the_others(tmp_path, drills, monkeypatch, capsys):
    def broken(tmp, count):
        raise OSError("no such thing")
    monkeypatch.setattr(drills, "DRILLS", {"a": broken, "b": lambda tmp, count: None})
    assert drills.main(["--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("FAIL") and "OSError" in out[0] and out[1].startswith("PASS")
    assert out[2] == "1 passed, 0 known failures, 1 failed"
