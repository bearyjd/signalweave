"""The handover bundle (ADR-0050)."""
import csv
import hashlib
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_api import handover
from signalweave_core import CoreService, history
from signalweave_core.workfiles import WorkFolder
from signalweave_events import format_ts, make_event
from test_event_history import client

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)  # fixed: nothing here depends on today
DAY = (NOW - timedelta(days=2)).date().isoformat()
AT = datetime.fromisoformat(f"{DAY}T12:00:00+00:00")


def _event(i: int, at: datetime) -> dict:
    return make_event(event_type="vision.vehicle.entered", node_id="pi-a", sensor_id="cam", when=at, zone="drive",
                      metadata={"track_id": f"t{i}"}, adapter="sim", synthetic=True).to_dict()


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path, profile="lab")
    for i, at in enumerate((AT, AT + timedelta(minutes=1), AT + timedelta(days=1))):
        assert core.ingest(json.dumps(_event(i, at)), NOW) == "accepted"
    core.audit(AT, "data.report", {"by": "me", "period": "day"})
    core.audit(AT, "auth.failed", {"from": "192.168.1.77"})
    core.audit(AT, "account.added", {"name": "partner@example.org", "by": "me"})
    core.audit(AT + timedelta(days=1), "data.report", {"period": "other-day"})
    core.close()
    return path


def _read(path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {n: zf.read(n) for n in zf.namelist()}


def _audit(db) -> list:
    core = CoreService(db, backfill=False)
    try:
        return core.audit_log()
    finally:
        core.close()


def _checked(files: dict[str, bytes]) -> None:
    said = dict(line.split("  ", 1)[::-1] for line in files["MANIFEST.sha256"].decode().splitlines())
    assert said == {n: hashlib.sha256(b).hexdigest() for n, b in files.items() if n != "MANIFEST.sha256"}


@pytest.mark.sqlite_only("the command and the work folder go by the database file")
def test_a_bundle_holds_the_day_and_is_recorded(db, tmp_path, capsys):
    note = tmp_path / "note.bin"
    note.write_bytes(b"\x00\xff not parsed =1+1")
    out = tmp_path / "b.zip"
    assert handover.main(["--core-db", db, "--since", DAY, "--until", DAY, "--out", str(out),
                          "--attach", str(note)]) == 0
    files = _read(out)
    assert sorted(files) == ["MANIFEST.sha256", "README.txt", "attachments/note.bin", "audit-records.jsonl",
                             "coverage.csv", "events.csv", "events.jsonl", "incident-log.txt"]
    _checked(files)
    assert files["attachments/note.bin"] == note.read_bytes()
    events = [json.loads(line) for line in files["events.jsonl"].decode().splitlines()]
    assert [e["metadata"]["track_id"] for e in events] == ["t0", "t1"]
    assert len(list(csv.DictReader(io.StringIO(files["events.csv"].decode())))) == 2
    assert "coverage.summary" in files["coverage.csv"].decode()
    records = files["audit-records.jsonl"].decode().splitlines()
    assert [json.loads(line)["detail"] for line in records] == [{"period": "day"}]  # no sign-in, account or name
    readme = files["README.txt"].decode()
    assert "Events: 2, of which 2 are simulated" in readme and "WHAT IT DOES NOT SHOW" in readme
    at, kind, detail = _audit(db)[-1]
    assert kind == "data.handover" and detail["events"] == 2 and detail["attached"] == 1
    assert detail["manifest_sha256"] == hashlib.sha256(files["MANIFEST.sha256"]).hexdigest()
    assert "note.bin" not in json.dumps(detail)  # a file name may say something of its own
    assert out.stat().st_mode & 0o777 == 0o600
    assert detail["manifest_sha256"] in capsys.readouterr().out
    assert not list(tmp_path.glob(".signalweave-work-*"))


@pytest.mark.sqlite_only("the command looks for the database file")
@pytest.mark.parametrize("case", ["exists", "no-db", "backwards", "missing", "folder", "twice", "newline"])
def test_nothing_is_made_when_something_is_wrong(db, tmp_path, case):
    out, since, until, extra, core_db = tmp_path / "b.zip", DAY, DAY, [], db
    a = tmp_path / "a"
    a.mkdir()
    (a / "f").write_text("1")
    (tmp_path / "f").write_text("2")
    if case == "exists":
        out.write_text("mine")
    elif case == "no-db":
        core_db = str(tmp_path / "typo.db")
    elif case == "backwards":
        until = "2000-01-01"
    elif case == "missing":
        extra = [str(tmp_path / "nope")]
    elif case == "folder":
        extra = [str(a)]
    elif case == "twice":
        extra = [str(a / "f"), str(tmp_path / "f")]
    elif case == "newline":
        (tmp_path / "x\ny").write_text("3")
        extra = [str(tmp_path / "x\ny")]
    args = ["--core-db", core_db, "--since", since, "--until", until, "--out", str(out)]
    for path in extra:
        args += ["--attach", path]
    before = len(_audit(db))
    assert handover.main(args) == 1
    assert (out.read_text() == "mine") if case == "exists" else not out.exists()
    assert len(_audit(db)) == before
    assert not (tmp_path / "typo.db").exists() and not list(tmp_path.glob(".signalweave-work-*"))


@pytest.mark.sqlite_only("the command and the work folder go by the database file")
def test_a_work_folder_of_a_killed_process_goes_and_one_in_use_stays(db, tmp_path):
    used = WorkFolder(db)
    left = tmp_path / ".signalweave-work-left"
    left.mkdir()
    (left / "lock").write_text("")  # nobody holds it
    (left / "events.jsonl").write_text("{}")
    fresh = tmp_path / ".signalweave-work-fresh"  # being made
    fresh.mkdir()
    core = CoreService(db, profile="lab")
    core.delete_events(NOW, "me", since=format_ts(AT), until=format_ts(AT + timedelta(hours=1)))
    core.close()
    assert not left.exists() and used.path.exists() and fresh.exists()
    assert used.path.stat().st_mode & 0o777 == 0o700
    used.remove()
    assert not used.path.exists()


@pytest.mark.sqlite_only("the command and the work folder go by the database file")
def test_a_full_disk_leaves_no_file_and_no_record(db, tmp_path, monkeypatch):
    monkeypatch.setattr(handover, "MIN_FREE", 10**18)
    out = tmp_path / "b.zip"
    before = len(_audit(db))
    assert handover.main(["--core-db", db, "--since", DAY, "--until", DAY, "--out", str(out)]) == 1
    assert not out.exists() and len(_audit(db)) == before
    assert handover.main(["--core-db", db, "--since", DAY, "--until", DAY, "--out", str(tmp_path / "no" / "b")]) == 1
    admin = client(db, tmp_path, "admin", tz="UTC")
    assert admin.get(f"/api/handover?day={DAY}").status_code == 507
    assert not list(tmp_path.glob(".signalweave-work-*"))


def test_the_admin_download_is_the_same_bundle_and_leaves_nothing(db, tmp_path):
    admin = client(db, tmp_path, "admin", tz="UTC")
    r = admin.get(f"/api/handover?day={DAY}")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert "signalweave-handover.zip" in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    _checked(files)
    assert not [n for n in files if n.startswith("attachments/")]
    _, kind, detail = _audit(db)[-1]
    assert kind == "data.handover" and detail["by"] == "admin" and detail["events"] == 2
    assert not list(tmp_path.glob(".signalweave-work-*"))
    assert admin.get(f"/api/handover?since={DAY}T02:00:00Z&until={DAY}T01:00:00Z").status_code == 422


def test_a_deletion_while_building_gives_no_bundle(db, tmp_path, monkeypatch):
    def gone(*a, **kw):
        raise history.EventsDeleted
    monkeypatch.setattr(history, "batches", gone)
    admin = client(db, tmp_path, "admin", tz="UTC")
    before = len([k for _, k, _ in _audit(db) if k == "data.handover"])
    assert admin.get(f"/api/handover?day={DAY}").status_code == 409
    assert admin.get(f"/api/handover?day={DAY}").status_code == 409  # the one-at-a-time lock was given back
    assert len([k for _, k, _ in _audit(db) if k == "data.handover"]) == before
    assert not list(tmp_path.glob(".signalweave-work-*"))
