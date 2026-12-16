"""scripts/camera_report.py on synthetic fixtures (every event carries provenance.synthetic = true)."""
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/camera_report.py"
spec = importlib.util.spec_from_file_location("camera_report", SCRIPT)
cr = importlib.util.module_from_spec(spec)
sys.modules["camera_report"] = cr  # dataclasses look the module up
spec.loader.exec_module(cr)

T0 = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)


def ts(s):
    return (T0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def pair(tid, enter, leave, direction="right", kind="person", dwell=None, flags=()):
    dwell = leave - enter if dwell is None else dwell
    mk = lambda et, s, extra: {  # noqa: E731
        "event_id": f"{tid}-{et}", "event_type": f"vision.{kind}.{et}", "sensor_id": "node-pi-webcam",
        "timestamp": ts(s), "quality": {"flags": list(flags)}, "provenance": {"synthetic": True},
        "metadata": {"track_id": tid, "direction": direction, **extra}}
    return [mk("entered", enter, {}), mk("exited", leave, {"dwell_s": dwell})]


EVENTS = (pair("t1", 10, 14, "right") + pair("t2", 100, 102, "left") + pair("t3", 200, 200, "stationary", dwell=0.0)
          + pair("t4", 300, 500, "stationary", dwell=200.0) + pair("t5", 400, 404, "right", kind="vehicle")
          + [{"event_id": "other", "event_type": "vision.person.entered", "sensor_id": "node-pi-cam",
              "timestamp": ts(5), "quality": {"flags": []}, "provenance": {"synthetic": True},
              "metadata": {"track_id": "zz", "direction": "up"}}])


def export(tmp_path):
    rows = []
    for e in EVENTS:
        if e["sensor_id"] != "node-pi-webcam":
            continue
        rows.append({"event_type": e["event_type"], "ts": e["timestamp"], **e["metadata"], "flags": []})
    p = tmp_path / "camera-events.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


def passes_file(tmp_path, text):
    p = tmp_path / "passes.txt"
    p.write_text(text)
    return p


def run(tmp_path, capsys, *args):
    assert cr.main([str(a) for a in args]) == 0
    return capsys.readouterr().out


def test_without_passes_there_is_no_precision_or_recall(tmp_path, capsys):
    out = run(tmp_path, capsys, export(tmp_path))
    assert "Tracks of this kind: 4" in out and "vehicle 1" in out
    assert "no hits, misses, precision or recall" in out
    assert "Recall" not in out and "Precision" not in out
    assert "right: 1" in out and "left: 1" in out and "stationary: 2" in out
    assert "0 s dwell: 1" in out and "`t3`" in out and "60 s or longer: 1" in out and "`t4`" in out
    assert "not a detection rate" in out and "`proven`" in out and "one trial" in out.lower()


def test_hits_misses_false_tracks_and_idle_windows(tmp_path, capsys):
    passes = passes_file(tmp_path, f"""# a comment
{ts(11)[:-5]}Z
{ts(60)[:-5]}Z,{ts(80)[:-5]}Z
{ts(99)[:-5]}Z,{ts(103)[:-5]}Z
idle {ts(190)[:-5]}Z,{ts(210)[:-5]}Z
""")
    out = run(tmp_path, capsys, export(tmp_path), "--passes", passes)
    assert "Passes: 3, hits: 2, misses: 1" in out
    assert "Recall (hits / passes): 67 % (95 % interval" in out and "2 of 3)" in out
    assert "Precision (tracks credited to a pass / all tracks): 50 %" in out and "2 of 4)" in out
    assert "False tracks (outside every pass window): 2" in out
    assert "tracks inside them: 1" in out
    assert "| 2 |" in out and "| miss |" in out


def test_a_pass_split_into_two_tracks_is_one_hit_and_counted_as_split(tmp_path, capsys):
    p = tmp_path / "e.jsonl"
    rows = [{"event_type": e["event_type"], "ts": e["timestamp"], **e["metadata"], "flags": []}
            for e in pair("a", 10, 12) + pair("b", 13, 15)]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = run(tmp_path, capsys, p, "--passes", passes_file(tmp_path, f"{ts(9)[:-5]}Z,{ts(16)[:-5]}Z\n"))
    assert "hits: 1, misses: 0, passes split into several tracks: 1" in out and "split into 2 tracks" in out
    assert "Recall (hits / passes): 100 %" in out and "all tracks): 100 %" in out
    assert "fewer than 10 passes" in out


def test_no_tracks_and_a_core_db_with_synthetic_events(tmp_path, capsys):
    db = tmp_path / "core.db"
    con = sqlite3.connect(db)
    con.execute("create table events (body text)")
    con.executemany("insert into events values (?)", [(json.dumps(e),) for e in EVENTS])
    con.commit()
    con.close()
    out = run(tmp_path, capsys, db, "--passes", passes_file(tmp_path, f"{ts(11)[:-5]}Z\n"), "--out", tmp_path / "r.md")
    assert "provenance.synthetic = true" in out and "Tracks of this kind: 4" in out  # node-pi-cam is ignored
    assert (tmp_path / "r.md").read_text().strip() == out.strip()
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    out = run(tmp_path, capsys, empty, "--passes", passes_file(tmp_path, f"{ts(11)[:-5]}Z\n"))
    assert "hits: 0, misses: 1" in out and "n/a (no tracks)" in out


def test_a_bad_passes_line_is_named_and_a_missing_file_is_an_error(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        cr.main([str(export(tmp_path)), "--passes", str(passes_file(tmp_path, "yesterday\n"))])
    assert "passes.txt:1" in str(exc.value)
    assert cr.main([str(tmp_path / "nope.jsonl")]) == 2


def _events_file(tmp_path, rows):
    p = tmp_path / "e.jsonl"
    rows = [{"event_type": e["event_type"], "ts": e["timestamp"], **e["metadata"], "flags": []} for e in rows]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


def test_one_static_track_does_not_make_three_passes_hits(tmp_path, capsys):
    p = _events_file(tmp_path, pair("s", 0, 1800, "stationary"))
    passes = passes_file(tmp_path, "".join(f"{ts(s)[:-5]}Z\n" for s in (300, 600, 1200)))
    out = run(tmp_path, capsys, p, "--passes", passes)
    assert "hits: 0, misses: 3" in out and "Recall (hits / passes): 0 %" in out
    assert "Precision (tracks credited to a pass / all tracks): 0 %" in out
    assert "Ambiguous tracks" in out and "credited to none): 1" in out and "`s`" in out


def test_one_short_track_between_two_passes_is_not_credited_to_both(tmp_path, capsys):
    p = _events_file(tmp_path, pair("a", 8, 12))
    passes = passes_file(tmp_path, f"{ts(5)[:-5]}Z\n{ts(15)[:-5]}Z\n")
    out = run(tmp_path, capsys, p, "--passes", passes)
    assert "hits: 0, misses: 2" in out and "credited to none): 1" in out


def test_a_track_per_pass_is_still_a_hit(tmp_path, capsys):
    p = _events_file(tmp_path, pair("a", 8, 12) + pair("b", 100, 104))
    passes = passes_file(tmp_path, f"{ts(10)[:-5]}Z,{ts(11)[:-5]}Z\n{ts(101)[:-5]}Z,{ts(102)[:-5]}Z\n")
    out = run(tmp_path, capsys, p, "--passes", passes, "--pad", "0")
    assert "hits: 2, misses: 0" in out and "credited to none): 0" in out
