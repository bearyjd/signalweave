"""Damaged spools that were set aside are deleted after 30 days (ADR-0025). Synthetic data only, temporary files, and
a clock and a monotonic clock that the test moves."""
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone

import pytest
from signalweave_edge import Spool, aside
from signalweave_edge.aside import KEEP_S, AsideFiles
from signalweave_events import make_event

pytestmark = pytest.mark.sqlite_only(reason="damages a SQLite spool of an edge node")
DAY = 86400.0


class Time:
    def __init__(self):
        self.clock, self.mono = 1_800_000_000.0, 500.0

    def time(self):
        return self.clock

    def monotonic(self):
        return self.mono

    def run(self, seconds):
        self.clock += seconds
        self.mono += seconds


@pytest.fixture
def now(monkeypatch):
    t = Time()
    monkeypatch.setattr(aside, "time", t)
    return t


def event(n):
    return make_event(sensor_id="wx", node_id="n1", event_type="weather.observation",
                      when=datetime(2026, 12, 29, tzinfo=timezone.utc), adapter="test", synthetic=True,
                      event_id=f"expiry-event-{n:06d}", metadata={"temp_c": 2, "raining": True})


def put(tmp_path, *names, content=b"readable events"):
    for name in names:
        (tmp_path / name).write_bytes(content)


def there(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if "damaged" in p.name)


def node_start(tmp_path, now, off=0.0):
    """A new process: the clock has gone on by `off`, the monotonic clock began again."""
    now.clock += off
    now.mono = 7.0
    files = AsideFiles(str(tmp_path / "spool.db"), 10)
    files.check(now=True)
    return files


def run_days(files, now, days):
    for _ in range(int(days * 24)):
        now.run(3600)
        files.check()


SET = ["spool.db.damaged-1", "spool.db.damaged-1-shm", "spool.db.damaged-1-wal"]


def test_a_set_is_deleted_after_30_days_of_running_and_not_before(tmp_path, now, caplog):
    put(tmp_path, *SET)
    files = node_start(tmp_path, now)
    run_days(files, now, 30 - 1 / 24)
    assert there(tmp_path) == SET
    with caplog.at_level(logging.WARNING):
        run_days(files, now, 1 / 24)
    assert there(tmp_path) == []
    assert [r.getMessage() for r in caplog.records if "was deleted 30 days" in r.getMessage()]
    assert json.loads((tmp_path / "spool.db.aside").read_bytes()) == {}


def test_it_looks_once_an_hour(tmp_path, now):
    put(tmp_path, *SET)
    files = node_start(tmp_path, now)
    files._sets[1]["age"] = KEEP_S
    now.run(3599)
    files.check()
    assert there(tmp_path) == SET
    now.run(1)
    files.check()
    assert there(tmp_path) == []


def test_the_age_is_kept_across_restarts(tmp_path, now):
    put(tmp_path, *SET)
    run_days(node_start(tmp_path, now), now, 20)
    files = node_start(tmp_path, now, off=60)
    run_days(files, now, 9.9)
    assert there(tmp_path) == SET
    run_days(files, now, 0.2)
    assert there(tmp_path) == []


@pytest.mark.parametrize("jump", [31 * DAY, 3650 * DAY, -3650 * DAY])
def test_a_clock_that_jumps_while_the_node_runs_deletes_nothing_early(tmp_path, now, jump):
    put(tmp_path, *SET)
    files = node_start(tmp_path, now)
    now.clock += jump
    run_days(files, now, 1)
    assert there(tmp_path) == SET and files._sets[1]["age"] == DAY


def test_a_clock_that_is_far_ahead_at_a_start_counts_as_one_day(tmp_path, now):
    put(tmp_path, *SET)
    node_start(tmp_path, now)
    files = node_start(tmp_path, now, off=3650 * DAY)
    assert there(tmp_path) == SET and files._sets[1]["age"] == DAY


def test_a_clock_that_is_behind_at_a_start_takes_nothing_away(tmp_path, now):
    put(tmp_path, *SET)
    run_days(node_start(tmp_path, now), now, 2)
    files = node_start(tmp_path, now, off=-3650 * DAY)
    assert files._sets[1]["age"] == 2 * DAY


def test_a_node_that_was_off_for_long_deletes_later_never_sooner(tmp_path, now):
    put(tmp_path, *SET)
    node_start(tmp_path, now)
    files = node_start(tmp_path, now, off=200 * DAY)
    assert there(tmp_path) == SET
    run_days(files, now, 29)
    assert there(tmp_path) == []


def test_files_from_before_start_their_30_days_at_the_first_look_however_old_their_times_are(tmp_path, now):
    put(tmp_path, *SET)
    for name in SET:
        os.utime(tmp_path / name, (0, 0))
    files = node_start(tmp_path, now)
    assert there(tmp_path) == SET and files._sets[1]["age"] == 0


def test_only_the_names_the_node_makes_are_deleted(tmp_path, now):
    mine = ["spool.db.damaged-1", "spool.db.damaged-10-wal", "spool.db.damaged-2"]
    others = ["spool.db", "spool.db-wal", "spool.db-shm", "spool.db.losses", "spool.db.damaged-11",
              "spool.db.damaged-0", "spool.db.damaged-01", "spool.db.damaged-1.bak", "spool.db.damaged-1-copy",
              "other.db.damaged-1", "spool.db.damaged-3-shm", "spool.db.damaged-4-part", "spool.db.damaged-4",
              "spool.db.damaged-4-wal"]
    put(tmp_path, *mine, *others)
    run_days(node_start(tmp_path, now), now, 31)
    assert all((tmp_path / n).exists() for n in others)
    assert not any((tmp_path / n).exists() for n in mine)


@pytest.mark.parametrize("name", ["spool.db.damaged-1", "spool.db.damaged-1-wal"])
def test_a_link_is_left_alone_and_so_is_what_it_points_to(tmp_path, now, name, caplog):
    (tmp_path / "precious").write_bytes(b"keep")
    put(tmp_path, "spool.db.damaged-1" if name.endswith("-wal") else "spool.db.damaged-1-wal")
    (tmp_path / name).symlink_to(tmp_path / "precious")
    before = there(tmp_path)
    with caplog.at_level(logging.WARNING):
        run_days(node_start(tmp_path, now), now, 62)
    assert there(tmp_path) == before and (tmp_path / "precious").read_bytes() == b"keep"
    assert len([r for r in caplog.records if "not a plain file" in r.getMessage()]) == 1


def test_a_link_as_index_is_removed_without_what_it_points_to(tmp_path, now):
    (tmp_path / "precious").write_bytes(b"keep")
    put(tmp_path, "spool.db.damaged-1")
    (tmp_path / "spool.db.damaged-1-shm").symlink_to(tmp_path / "precious")
    run_days(node_start(tmp_path, now), now, 31)
    assert there(tmp_path) == [] and (tmp_path / "precious").read_bytes() == b"keep"


def test_a_directory_with_such_a_name_is_left_alone(tmp_path, now):
    (tmp_path / "spool.db.damaged-1").mkdir()
    put(tmp_path, "spool.db.damaged-2")
    run_days(node_start(tmp_path, now), now, 31)
    assert there(tmp_path) == ["spool.db.damaged-1"]


def test_a_new_file_under_an_old_number_starts_from_nothing(tmp_path, now):
    """An older version of the node, or a person, put another file there while this one was not running."""
    put(tmp_path, *SET)
    run_days(node_start(tmp_path, now), now, 29)
    (tmp_path / "spool.db.damaged-1").unlink()
    put(tmp_path, "spool.db.damaged-1", content=b"another spool, newer")
    files = node_start(tmp_path, now, off=DAY)
    assert files._sets[1]["age"] == 0
    run_days(files, now, 29)
    assert (tmp_path / "spool.db.damaged-1").exists()


def test_an_index_or_journal_that_appears_later_does_not_start_the_days_again(tmp_path, now):
    """A person who opened the file to look for events."""
    put(tmp_path, "spool.db.damaged-1")
    files = node_start(tmp_path, now)
    run_days(files, now, 29)
    put(tmp_path, "spool.db.damaged-1-wal", "spool.db.damaged-1-shm")
    run_days(files, now, 1)
    assert there(tmp_path) == []


@pytest.mark.parametrize("stuck", ["", "-wal", "-shm"])
def test_a_deletion_that_fails_is_said_once_tried_again_and_stops_nothing(tmp_path, now, monkeypatch, caplog, stuck):
    put(tmp_path, *SET, "spool.db.damaged-2")
    real, broken = os.unlink, [True]

    def unlink(path, *a, **k):
        if broken[0] and str(path) == str(tmp_path / f"spool.db.damaged-1{stuck}"):
            raise PermissionError("read only")
        return real(path, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    files = node_start(tmp_path, now)
    with caplog.at_level(logging.WARNING):
        run_days(files, now, 31)
    assert there(tmp_path) == [f"spool.db.damaged-1{stuck}"]  # the rest is gone, the other set too
    said = [r for r in caplog.records if "cannot be deleted" in r.getMessage()]
    assert len(said) == 1
    broken[0] = False
    run_days(node_start(tmp_path, now, off=60), now, 1)  # also after a restart, without another 30 days
    assert there(tmp_path) == []  # also the index, which holds no event but would keep the number taken


@pytest.mark.parametrize("body", [b"", b"garbage", b"[]", b'{"1": {}}', b'{"x": 1}',
                                  b'{"1": {"age": NaN, "seen": 0, "file": null, "journal": null}}',
                                  b'{"1": {"age": -5, "seen": 0, "file": null, "journal": null}}',
                                  b"[" * 4000,
                                  b'{"1": {"age": 1' + b"0" * 400 + b', "seen": 0, "file": null, "journal": null}}'])
def test_a_record_that_cannot_be_read_only_makes_deletion_later(tmp_path, now, body):
    put(tmp_path, *SET)
    (tmp_path / "spool.db.aside").write_bytes(body)
    files = node_start(tmp_path, now)
    assert there(tmp_path) == SET and files._sets[1]["age"] == 0
    run_days(node_start(tmp_path, now), now, 30)
    assert there(tmp_path) == []


@pytest.mark.parametrize("what", ["directory", "link", "pipe"])
def test_a_record_that_cannot_be_written_does_not_stop_the_count(tmp_path, now, what, caplog):
    put(tmp_path, *SET)
    record = tmp_path / "spool.db.aside"
    if what == "directory":
        record.mkdir()
    elif what == "link":
        (tmp_path / "precious").write_bytes(b"keep")
        record.symlink_to(tmp_path / "precious")
    else:
        os.mkfifo(record)
    with caplog.at_level(logging.WARNING):
        run_days(node_start(tmp_path, now), now, 31)
    assert there(tmp_path) == []
    assert len([r for r in caplog.records if "cannot be kept" in r.getMessage()]) == 1
    if what == "link":
        assert (tmp_path / "precious").read_bytes() == b"keep"


def test_a_spool_in_memory_looks_at_nothing(tmp_path, now, monkeypatch):
    monkeypatch.chdir(tmp_path)
    put(tmp_path, ":memory:.damaged-1")
    spool = Spool(":memory:")
    spool.aside.check(now=True)
    assert there(tmp_path) == [":memory:.damaged-1"] and not list(tmp_path.glob("*.aside"))


def test_anything_unexpected_is_logged_and_does_not_reach_the_node(tmp_path, now, monkeypatch, caplog):
    def boom(*_a):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(AsideFiles, "_look", boom)
    with caplog.at_level(logging.WARNING):
        spool = Spool(str(tmp_path / "spool.db"))
        spool.enqueue(event(1))
    assert spool.backlog() == 1 and "cannot be looked at" in caplog.text


def damage(tmp_path):
    (tmp_path / "spool.db").write_bytes(b"garbage " * 1000)


def test_a_spool_that_the_node_sets_aside_is_deleted_30_days_later_and_the_counts_stay(tmp_path, now):
    damage(tmp_path)
    spool = Spool(str(tmp_path / "spool.db"))
    spool.enqueue(event(1))
    assert there(tmp_path) == ["spool.db.damaged-1"]
    counts = (spool.losses.lost, spool.losses.damaged, spool.set_aside, spool.dropped, spool.evicted)
    for _ in range(30 * 24 - 1):
        now.run(3600)
        spool.enqueue(event(1))
    assert there(tmp_path) == ["spool.db.damaged-1"]
    now.run(3600)
    spool.enqueue(event(2))
    assert there(tmp_path) == []
    assert (spool.losses.lost, spool.losses.damaged, spool.set_aside, spool.dropped, spool.evicted) == counts
    assert counts[:3] == (0, 1, 1) and spool.backlog() == 2 and spool.state() == "damaged"
    spool.db.close()
    again = Spool(str(tmp_path / "spool.db"))
    assert (again.losses.lost, again.losses.damaged, again.backlog(), again.state()) == (0, 1, 2, "ok")


def test_with_every_number_taken_a_deletion_lets_the_next_damaged_spool_be_set_aside(tmp_path, now):
    put(tmp_path, *[f"spool.db.damaged-{n}" for n in range(1, 11)])
    damage(tmp_path)
    spool = Spool(str(tmp_path / "spool.db"))
    spool.RETRY_S = spool._retry_at = 0.0
    spool.enqueue(event(1))
    assert spool.fault == "damaged" and spool.held == 1
    for _ in range(30):
        now.run(DAY)
        spool.enqueue(event(1))
    assert (spool.fault, spool.held, spool.set_aside) == (None, 0, 1)
    assert there(tmp_path) == ["spool.db.damaged-1"]
    assert (tmp_path / "spool.db.damaged-1").read_bytes() == b"garbage " * 1000
    assert spool.aside._sets[1]["age"] == 0  # its own 30 days, not those of the one before it


def test_the_journal_goes_with_its_file_and_the_live_spool_stays(tmp_path, now):
    first = Spool(str(tmp_path / "spool.db"))
    first.enqueue(event(1))
    first.db.execute("UPDATE spool SET payload='[]'")
    first.db.commit()
    kept = {s: (tmp_path / f"spool.db{s}").read_bytes() for s in ("", "-wal")}
    first.db.close()
    for s, content in kept.items():
        (tmp_path / f"spool.db{s}").write_bytes(content)
    spool = Spool(str(tmp_path / "spool.db"))
    assert {"spool.db.damaged-1", "spool.db.damaged-1-wal"} <= set(there(tmp_path))
    spool.enqueue(event(2))
    now.run(31 * DAY)
    spool.enqueue(event(3))
    assert there(tmp_path) == []
    assert spool.backlog() == 2 and spool.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    spool.db.close()
    other = sqlite3.connect(tmp_path / "spool.db")
    assert other.execute("SELECT COUNT(*) FROM spool").fetchone() == (2,)


def test_a_name_that_is_given_again_is_forgotten_and_others_are_not(tmp_path, now):
    put(tmp_path, "spool.db.damaged-1", "spool.db.damaged-2")
    files = node_start(tmp_path, now)
    files.forget(files.name(1))
    assert list(files._sets) == [2]


def test_a_set_that_a_person_removed_leaves_no_entry(tmp_path, now):
    put(tmp_path, "spool.db.damaged-1")
    files = node_start(tmp_path, now)
    (tmp_path / "spool.db.damaged-1").unlink()
    files.check(now=True)
    assert files._sets == {} and json.loads((tmp_path / "spool.db.aside").read_bytes()) == {}


def test_without_a_path_nothing_is_looked_at(tmp_path, now, monkeypatch):
    monkeypatch.chdir(tmp_path)
    put(tmp_path, "None.damaged-1")
    run_days(AsideFiles(None, 10), now, 31)
    assert there(tmp_path) == ["None.damaged-1"] and not list(tmp_path.glob("*.aside"))


def test_a_file_that_cannot_be_looked_at_is_said_and_the_others_go_on(tmp_path, now, monkeypatch, caplog):
    put(tmp_path, "spool.db.damaged-1", "spool.db.damaged-2")
    real = os.lstat

    def lstat(path, *a, **k):
        if str(path).endswith("damaged-1"):
            raise PermissionError("not now")
        return real(path, *a, **k)
    monkeypatch.setattr(os, "lstat", lstat)
    with caplog.at_level(logging.WARNING):
        run_days(node_start(tmp_path, now), now, 31)
    monkeypatch.undo()
    assert there(tmp_path) == ["spool.db.damaged-1"]
    assert len([r for r in caplog.records if "cannot be looked at" in r.getMessage()]) == 1


def test_a_second_set_under_a_name_that_was_stuck_is_said_again(tmp_path, now, monkeypatch, caplog):
    real, broken = os.unlink, [True]

    def unlink(path, *a, **k):
        if broken[0] and str(path).endswith("damaged-1"):
            raise PermissionError("read only")
        return real(path, *a, **k)
    monkeypatch.setattr(os, "unlink", unlink)
    put(tmp_path, "spool.db.damaged-1")
    files = node_start(tmp_path, now)
    with caplog.at_level(logging.WARNING):
        run_days(files, now, 31)
        broken[0] = False
        run_days(files, now, 1)
        broken[0] = True
        put(tmp_path, "spool.db.damaged-1", content=b"the next one")
        run_days(files, now, 31)
    assert len([r for r in caplog.records if "cannot be deleted" in r.getMessage()]) == 2


@pytest.mark.parametrize("age,seen,believed", [
    (0, 0, True), (5, 1e12, True), (1e12, 0, True), (-1, 0, False), (2e12, 0, False), (5, -1, False), (5, 2e12, False)])
def test_only_times_that_can_be_right_are_taken_from_the_record(tmp_path, age, seen, believed):
    (tmp_path / "spool.db.aside").write_text(json.dumps({"1": {"age": age, "seen": seen, "file": [1, 2],
                                                              "journal": None}}))
    assert bool(AsideFiles(str(tmp_path / "spool.db"), 10)._sets) is believed


def test_the_record_is_private_of_a_fixed_size_and_leaves_no_file_open(tmp_path, now):
    before = len(os.listdir("/proc/self/fd"))
    put(tmp_path, "spool.db.damaged-1")
    run_days(node_start(tmp_path, now), now, 1)
    node_start(tmp_path, now)
    assert len(os.listdir("/proc/self/fd")) == before
    record = tmp_path / "spool.db.aside"
    assert (record.stat().st_mode & 0o777, record.stat().st_size) == (0o600, 4096)


def test_a_record_written_in_part_is_said_and_said_again_after_it_worked(tmp_path, now, monkeypatch, caplog):
    real, short = os.pwrite, [True]
    monkeypatch.setattr(os, "pwrite", lambda fd, body, at: 3 if short[0] else real(fd, body, at))
    files = AsideFiles(str(tmp_path / "spool.db"), 10)
    with caplog.at_level(logging.WARNING):
        for broken in (True, True, False, True):
            short[0] = broken
            files.check(now=True)
    assert len([r for r in caplog.records if "cannot be kept" in r.getMessage()]) == 2
