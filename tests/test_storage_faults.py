"""A full or damaged disk (ADR-0025): the edge goes on without its spool, what a node lost is shown to operators, and
the server says that its own storage is the trouble instead of blaming the nodes. Synthetic data only."""
import json
import os
import signal
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from signalweave_core import CoreService, advisories, cameras, homeassistant, mqtt_ingest, nodecare, storagewatch
from signalweave_core.attention import Attention
from signalweave_core.mqtt_ingest import handle
from signalweave_core.storage import SqliteStorage, StoredStateUnreadable, sqlite_fault_kind
from signalweave_core.storagewatch import (
    LOSS_SHOWN,
    LossClock,
    StorageWatch,
    note_losses,
    recent_losses,
    stored_fault,
)
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge import main as edge_main
from signalweave_edge.losses import LossRecord
from signalweave_events import format_ts, make_event
from signalweave_events.privacy import EVENT_TYPES, violation
from signalweave_sdk import AdapterHealth, SensorAdapter

T0 = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
SQLITE_FILE = pytest.mark.sqlite_only(reason="damages or limits a SQLite file")
PW = "correct horse battery"
H = {"x-signalweave": "1"}


def event(n, node="n1", *, sensor="wx", kind="weather.observation", when=T0, **meta):
    return make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="test", synthetic=False,
                      event_id=f"fault-event-{n:06d}", metadata=meta or {"temp_c": 2, "raining": True})


# -- the edge --------------------------------------------------------------------------------------------
class Probe(SensorAdapter):
    """One reading per poll, in a zone if one is given."""
    adapter_name = "probe"

    def __init__(self, sensor_id, node_id="n1", zone=None):
        self.sensor_id, self.node_id, self.zone, self.polls = sensor_id, node_id, zone, 0
        self.config, self.health = {}, AdapterHealth()

    def capabilities(self):
        raise RuntimeError("not described here")

    def start(self): ...

    def stop(self): ...

    def poll(self, now):
        self.polls += 1
        return [make_event(sensor_id=self.sensor_id, node_id=self.node_id, event_type="weather.observation", when=now,
                           adapter="probe", synthetic=True, zone=self.zone,
                           event_id=f"{self.sensor_id}-reading-{self.polls:06d}", metadata={"temp_c": self.polls})]


def edge(path, *adapters, transport=None, masked=(), up=False, **limits):
    transport = transport or MemoryTransport()
    transport.up = up
    spool = Spool(str(path), **limits)
    spool.RETRY_S = 0.0  # try the file again at every write
    return EdgeNode("n1", list(adapters), PrivacyFilter(PrivacyPolicy("production", frozenset(masked)), "n1"), spool,
                    transport, require_ack=True, heartbeat_s=0, status_s=0)


def fill_up(spool):
    spool.db.execute(f"PRAGMA max_page_count={spool.db.execute('PRAGMA page_count').fetchone()[0]}")


def make_room(spool):
    spool.db.execute("PRAGMA max_page_count=1000000")


def ticks(node, first, count):
    for s in range(first, first + count):
        node.tick(T0 + timedelta(seconds=s))


def in_file(spool):
    return spool.db.execute("SELECT COUNT(*) FROM spool WHERE sent=0").fetchone()[0]


def sent_ids(transport):
    return [json.loads(p)["event_id"] for _, p in transport.log]


@SQLITE_FILE
def test_a_full_disk_stops_neither_the_node_nor_its_adapters(tmp_path):
    a, b = Probe("a"), Probe("b")
    node = edge(tmp_path / "spool.db", a, b)
    ticks(node, 0, 3)
    assert in_file(node.spool) == 6
    fill_up(node.spool)
    ticks(node, 3, 200)
    assert (a.polls, b.polls) == (203, 203)
    stored, held = in_file(node.spool), node.spool.held
    assert node.spool.fault == "full" and stored + held == 406 and held > 300
    assert node.spool.backlog() == 406 and node.spool.dropped == 0
    make_room(node.spool)
    ticks(node, 203, 1)
    assert node.spool.fault is None and node.spool.held == 0 and in_file(node.spool) == 408
    node.transport.up = True
    core = CoreService(profile="production", node_rate=0)
    while node.spool.backlog():
        node.flush()
        for topic, payload in node.transport.log:
            node.transport.acks.append(json.loads(handle(core, topic, payload, T0 + timedelta(hours=1))[1])["event_id"])
        node.transport.log.clear()
    rows = {r[0] for r in core.db.execute("SELECT event_id FROM events")}
    assert rows == {f"{s}-reading-{n:06d}" for s in "ab" for n in range(1, 205)}  # each one, and nothing else
    assert core.counters["accepted"] == 408 and core.counters["duplicate"] == 0
    assert node.spool.losses.lost == 0


@SQLITE_FILE
def test_a_node_with_a_full_disk_still_delivers_from_memory_and_sends_nothing_twice(tmp_path):
    node = edge(tmp_path / "spool.db", Probe("a"), up=True)
    ticks(node, 0, 1)
    fill_up(node.spool)
    node.spool.RETRY_S = 1e9
    ticks(node, 1, 100)
    assert node.spool.fault == "full"
    ids = sent_ids(node.transport)
    assert len(ids) == len(set(ids)) == 101  # published once each, though the file could not record it
    node.transport.acks = [(i, "accepted") for i in ids]
    node.flush()
    assert node.spool.backlog() == 0 and node.spool.held == 0
    node.spool._retry_at = 0.0
    make_room(node.spool)
    node.flush()
    assert node.spool.fault is None and in_file(node.spool) == 0  # what core confirmed meanwhile is recorded
    assert len(node.transport.log) == 101
    for payload, sent in node.spool.db.execute("SELECT payload, sent FROM spool"):
        assert (payload, sent) == ("", 1)


@SQLITE_FILE
def test_rows_finished_while_the_disk_was_full_do_not_hide_the_ones_behind_them(tmp_path):
    spool = Spool(str(tmp_path / "s.db"))
    spool.RETRY_S = 1e9
    for n in range(10):
        spool.enqueue(event(n))
    spool.db.execute("PRAGMA query_only=ON")  # no write at all succeeds
    rows = spool.pending(limit=3)
    spool.mark_published_many([seq for seq, _ in rows])
    assert spool.fault == "unwritable"
    assert spool.confirm(["fault-event-000000", "fault-event-000005", "not-one-of-ours"]) == 2
    spool.mark_sent(rows[1][0])
    assert spool.backlog() == 7
    ids = [json.loads(p)["event_id"][-1] for _, p in spool.pending(limit=4, retry_after=30)]
    assert ids == ["3", "4", "6", "7"]  # 2 was just published
    # and is due again, behind those never published
    assert [json.loads(p)["event_id"][-1] for _, p in spool.pending(limit=7)] == ["3", "4", "6", "7", "8", "9", "2"]
    spool.db.execute("PRAGMA query_only=OFF")
    spool._retry_at = 0.0
    spool.enqueue(event(10))
    assert spool.fault is None and spool.backlog() == 8
    assert spool.db.execute("SELECT COUNT(*) FROM spool WHERE sent=1").fetchone() == (3,)


@SQLITE_FILE
def test_memory_is_bounded_and_every_drop_is_counted(tmp_path):
    node = edge(tmp_path / "spool.db", Probe("a"), hold_max=50)
    ticks(node, 0, 1)
    node.spool.db.execute("PRAGMA query_only=ON")
    ticks(node, 1, 120)
    assert (node.spool.held, node.spool.dropped, node.spool.losses.lost) == (50, 70, 70)
    assert (node.status()["spool_held"], node.status()["spool_dropped"], node.status()["events_lost"]) == (50, 70, 70)
    node.spool.db.execute("PRAGMA query_only=OFF")
    ticks(node, 121, 1)
    kept = [i for i, in node.spool.db.execute("SELECT event_id FROM spool ORDER BY seq")]
    assert kept == ["a-reading-000001"] + [f"a-reading-{n:06d}" for n in range(72, 123)]  # the oldest went first
    assert node.spool.losses.lost == 70 and node.spool.held == 0


@SQLITE_FILE
def test_memory_is_bounded_in_bytes_too(tmp_path):
    spool = Spool(str(tmp_path / "s.db"), hold_bytes=5_000)
    spool.db.execute("PRAGMA query_only=ON")
    for n in range(100):
        spool.enqueue(event(n))
    size = sum(len(p) for _, p in spool.pending())
    assert 4_000 < size <= 5_000 and spool.held + spool.dropped == 100 and spool.dropped > 80


@SQLITE_FILE
@pytest.mark.parametrize("restarts", [1, 2])
def test_a_garbage_spool_is_set_aside_and_the_edge_starts(tmp_path, restarts):
    path = tmp_path / "spool.db"
    for n in range(1, restarts + 1):
        garbage = f"garbage {n} ".encode() * 1000
        path.write_bytes(garbage)
        path.chmod(0o644)
        node = edge(path, Probe("a"), up=True)
        aside = tmp_path / f"spool.db.damaged-{n}"
        assert aside.read_bytes() == garbage and aside.stat().st_mode & 0o777 == 0o600
        assert node.spool.fault is None and node.spool.state() == "damaged"
        ticks(node, 10 * n, 2)
        assert sent_ids(node.transport) == ["a-reading-000001", "a-reading-000002"]
        assert node.spool.losses.damaged == n
        node.spool.db.close()
    assert (tmp_path / "spool.db.damaged-1").read_bytes().startswith(b"garbage 1 ")  # not overwritten by the second


@SQLITE_FILE
def test_a_spool_damaged_while_the_node_runs_is_replaced_without_losing_the_reading(tmp_path):
    path = tmp_path / "spool.db"
    node = edge(path, Probe("a"))
    ticks(node, 0, 2)
    node.spool.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    (page,) = node.spool.db.execute("SELECT rootpage FROM sqlite_master WHERE name='spool'").fetchone()
    with path.open("r+b") as f:
        f.seek((page - 1) * 4096)
        f.write(b"\xff" * 4096)
    node.spool.db.execute("PRAGMA shrink_memory")
    other = sqlite3.connect(path)  # a write by another connection makes this one read its pages again
    other.execute("PRAGMA user_version=1")
    other.commit()
    other.close()
    ticks(node, 2, 1)
    assert node.spool.set_aside == 1 and node.spool.held == 0
    assert [i for i, in node.spool.db.execute("SELECT event_id FROM spool")] == ["a-reading-000003"]
    assert (tmp_path / "spool.db.damaged-1").exists()


@SQLITE_FILE
def test_a_disk_that_damages_every_file_does_not_get_files_without_end(tmp_path, monkeypatch):
    monkeypatch.setattr(Spool, "MAX_ASIDE", 2)
    path = tmp_path / "spool.db"
    for n in range(3):
        path.write_bytes(b"garbage" * 1000)
        spool = Spool(str(path))
        spool.enqueue(event(1))
        if n < 2:
            spool.db.close()  # or its journal repairs the file
    assert spool.fault == "damaged" and spool.held == 1 and spool.pending()  # it goes on in memory
    assert path.read_bytes() == b"garbage" * 1000
    assert sorted(p.name for p in tmp_path.glob("*damaged*")) == ["spool.db.damaged-1", "spool.db.damaged-2"]


@SQLITE_FILE
def test_a_directory_that_is_not_there_yet_holds_events_until_it_is(tmp_path):
    spool = Spool(str(tmp_path / "late" / "spool.db"))
    spool.RETRY_S = 0.0
    spool.enqueue(event(1))
    assert spool.fault == "unwritable" and spool.held == 1 and spool.backlog() == 1
    (tmp_path / "late").mkdir()
    spool._retry_at = 0.0
    spool.enqueue(event(2))
    assert spool.fault is None and spool.held == 0 and in_file(spool) == 2


def test_an_error_that_is_not_the_disk_is_still_raised():
    spool = Spool()
    spool.db.close()
    with pytest.raises(sqlite3.ProgrammingError):
        spool.enqueue(event(1))


@SQLITE_FILE
def test_what_is_only_in_memory_when_the_process_ends_is_counted_as_lost(tmp_path):
    node = edge(tmp_path / "spool.db", Probe("a"))
    ticks(node, 0, 1)
    node.spool.db.execute("PRAGMA query_only=ON")
    ticks(node, 1, 7)
    node.stop(T0)
    assert node.spool.losses.lost == 7
    assert LossRecord(str(tmp_path / "spool.db.losses")).lost == 7


@SQLITE_FILE
def test_a_stop_saves_what_is_in_memory_if_there_is_room_again(tmp_path):
    node = edge(tmp_path / "spool.db", Probe("a"))
    ticks(node, 0, 1)
    node.spool.db.execute("PRAGMA query_only=ON")
    ticks(node, 1, 7)
    node.spool.db.execute("PRAGMA query_only=OFF")
    node.spool._retry_at = float("inf")  # not due yet: a stop does not wait for that
    node.stop(T0)
    assert node.spool.losses.lost == 0 and in_file(node.spool) == 8


@SQLITE_FILE
def test_the_totals_outlive_a_restart_and_a_damaged_spool(tmp_path):
    path = tmp_path / "spool.db"
    spool = Spool(str(path), max_rows=10)
    for n in range(25):
        spool.enqueue(event(n))
    assert spool.evicted == 15 and spool.losses.lost == 15
    spool.db.close()
    path.write_bytes(b"garbage" * 1000)
    again = Spool(str(path))
    assert (again.evicted, again.losses.lost, again.losses.damaged) == (0, 15, 1)
    assert (tmp_path / "spool.db.losses").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("content", [
    b"", b"garbage", b"[]", b"\xff\xfe" * 90, b'{"lost": -1, "damaged": 0}', b'{"lost": 1.5, "damaged": 0}',
    b'{"lost": true, "damaged": 0}', b'{"lost": 1}', b'{"lost": 1e400, "damaged": 0}',
    b'{"lost": 1000000000001, "damaged": 0}'])
def test_an_unreadable_count_starts_again_and_never_stops_the_node(tmp_path, content):
    path = tmp_path / "losses"
    path.write_bytes(content)
    record = LossRecord(str(path))
    assert (record.lost, record.damaged) == (0, 0)
    record.add(lost=3)
    assert LossRecord(str(path)).lost == 3


def test_the_count_is_written_over_itself_so_that_a_full_disk_takes_it(tmp_path):
    path = tmp_path / "losses"
    record = LossRecord(str(path))
    before = path.stat()
    record.add(lost=123_456, damaged=2)
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_blocks) == (before.st_ino, before.st_size, before.st_blocks)


def test_a_count_that_cannot_be_kept_is_in_memory_and_said_once(tmp_path, caplog):
    for path in (str(tmp_path / "no" / "losses"), None):
        record = LossRecord(path)
        record.add(lost=1)
        record.add(lost=1)
        assert record.lost == 2
    assert caplog.text.count("cannot be kept") == 1


def test_the_largest_count_is_read_back_and_no_file_is_left_open(tmp_path):
    path = tmp_path / "losses"
    path.write_text('{"lost": 1000000000000, "damaged": 0}')
    before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
    records = [LossRecord(str(path)) for _ in range(20)]
    assert records[-1].lost == 10**12
    if before:
        assert len(os.listdir("/proc/self/fd")) < before + 20


@SQLITE_FILE
@pytest.mark.parametrize("change", [
    "payload=CAST(X'7bff7d' AS TEXT)",  # not UTF-8 any more: Python raises this, without a result code
    "payload=X'7b7d'", "payload='{\"event_id\": '", "payload='[]'",
    "payload=replace(payload, 'fault-event', 'fault-evenu')",
    "seq=-5"])
@pytest.mark.parametrize("retry", [0.0, 1e9])
def test_one_row_that_is_no_event_any_more_does_not_silence_the_node(tmp_path, change, retry):
    path = tmp_path / "spool.db"
    spool = Spool(str(path))
    for n in range(5):
        spool.enqueue(event(n))
    spool.db.execute(f"UPDATE spool SET {change} WHERE event_id='fault-event-000002'")
    spool.db.commit()
    spool.db.close()
    node = edge(path, Probe("a"))
    node.spool.RETRY_S = retry
    node.transport.window_free = lambda: 500 if node.transport.up else 0  # as MQTT: nothing is offered while down
    ticks(node, 0, 30)
    node.transport.up = True
    ticks(node, 30, 30)
    assert sent_ids(node.transport) == [f"a-reading-{n:06d}" for n in range(1, 61)]
    assert (node.spool.state(), node.spool.set_aside, node.spool.losses.damaged) == ("damaged", 1, 1)
    kept = sqlite3.connect(tmp_path / "spool.db.damaged-1")
    assert kept.execute("SELECT COUNT(*) FROM spool WHERE sent=0").fetchone() == (5,)
    kept.close()


@SQLITE_FILE
def test_a_row_that_goes_bad_while_the_node_runs_is_found_when_it_is_read(tmp_path):
    node = edge(tmp_path / "spool.db", Probe("a"))
    ticks(node, 0, 3)
    node.spool.db.execute("UPDATE spool SET payload=CAST(X'ff' AS TEXT) WHERE seq=2")
    node.spool.db.commit()
    node.transport.up = True
    ticks(node, 3, 2)
    assert node.spool.set_aside == 1 and sent_ids(node.transport)[-1] == "a-reading-000005"


@SQLITE_FILE
def test_a_file_whose_table_is_not_the_spools_any_more_is_damaged(tmp_path):
    path = tmp_path / "spool.db"
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE spool (seq INTEGER PRIMARY KEY, wrong TEXT)")
    other.close()
    spool = Spool(str(path))
    spool.enqueue(event(1))
    assert (spool.fault, spool.set_aside, spool.held, in_file(spool)) == (None, 1, 0, 1)


@SQLITE_FILE
def test_a_damaged_index_is_found_at_the_start(tmp_path):
    path = tmp_path / "spool.db"
    spool = Spool(str(path))
    for n in range(5):
        spool.enqueue(event(n))
    (page,) = spool.db.execute("SELECT rootpage FROM sqlite_master WHERE name='ix_spool_sent'").fetchone()
    spool.db.close()
    with path.open("r+b") as f:
        f.seek((page - 1) * 4096)
        f.write(b"\x0a" + bytes(4095))  # an index without entries: no read fails, and no event is found
    assert Spool(str(path)).set_aside == 1


@SQLITE_FILE
def test_nothing_is_moved_into_a_file_that_cannot_be_read(tmp_path):
    spool = Spool(str(tmp_path / "s.db"))
    spool.RETRY_S = 0.0
    spool.enqueue(event(1))
    real, broken = spool.db, [True]

    class Unreadable:
        """Takes every write, and fails to read the events (a bad place on the card)."""
        def execute(self, sql, *a):
            if broken[0] and sql.lstrip().startswith(("SELECT seq", "SELECT COUNT")):
                raise error(sqlite3.SQLITE_IOERR_READ)
            return real.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(real, name)

    spool.db = Unreadable()
    assert spool.pending() == [] and spool.fault == "unwritable"
    for n in range(2, 6):
        spool.enqueue(event(n))
    assert spool.held == 4 and in_file(SimpleNamespace(db=real)) == 1
    assert [json.loads(p)["event_id"][-1] for _, p in spool.pending()] == ["2", "3", "4", "5"]  # sent from memory
    broken[0] = False
    spool.enqueue(event(6))
    assert (spool.fault, spool.held, spool.backlog(), spool.set_aside) == (None, 0, 6, 0)


def on_disk(folder):
    return {n for n in range(300) if any(f"fault-event-{n:06d}\"".encode() in p.read_bytes()
                                         for p in folder.iterdir() if p.is_file())}


def killed_edge(path):
    """What a killed edge leaves: 20 events in the file and 10 more in the journal only."""
    first = Spool(str(path))
    for n in range(20):
        first.enqueue(event(n))
    first.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for n in range(20, 30):
        first.enqueue(event(n))
    files = {s: (path.parent / (path.name + s)).read_bytes() for s in ("", "-wal")}
    first.db.close()
    for s, content in files.items():
        (path.parent / (path.name + s)).write_bytes(content)


@SQLITE_FILE
@pytest.mark.parametrize("room", [True, False], ids=["set aside", "no name left"])
def test_the_journal_of_a_damaged_spool_is_not_deleted(tmp_path, monkeypatch, room):
    if not room:
        if not hasattr(sqlite3.Connection, "setconfig"):
            pytest.skip("needs Python 3.12")
        monkeypatch.setattr(Spool, "MAX_ASIDE", 0)
    path, wal = tmp_path / "spool.db", tmp_path / "spool.db-wal"
    killed_edge(path)
    for p in (path, wal):
        with p.open("r+b") as f:
            f.write(b"\xee" * 32)
    assert on_disk(tmp_path) == set(range(30))
    spool = Spool(str(path))
    assert spool.state() == "damaged"
    assert on_disk(tmp_path) == set(range(30))
    if room:
        assert (tmp_path / "spool.db.damaged-1-wal").stat().st_mode & 0o777 == 0o600


def renames(monkeypatch, fails):
    """`os.rename`, which fails where `fails(source, target)` says so. Returns the calls made so far."""
    real, calls = os.rename, []

    def rename(a, b):
        calls.append((str(a), str(b)))
        if fails(str(a), str(b)):
            raise OSError("not now")
        real(a, b)
    monkeypatch.setattr(os, "rename", rename)
    return calls


def spool_with_a_bad_row(path):
    """A good event and a row that is none, both only in the journal, as a killed edge leaves them."""
    first = Spool(str(path))
    first.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    first.enqueue(event(1))
    first.enqueue(event(2))
    first.db.execute("UPDATE spool SET payload='[]' WHERE seq=2")
    first.db.commit()
    files = {s: (path.parent / (path.name + s)).read_bytes() for s in ("", "-wal")}
    first.db.close()
    for s, content in files.items():
        (path.parent / (path.name + s)).write_bytes(content)


def kept_events(folder):
    """The events in the damaged copies, read as a person would."""
    found = []
    for copy in sorted(folder.glob("*.damaged-?")):
        db = sqlite3.connect(copy)
        found += [i for i, in db.execute("SELECT event_id FROM spool WHERE sent=0")]
        db.close()
    return found


@SQLITE_FILE
@pytest.mark.parametrize("fails", ["", "-wal", "-shm", "last"], ids=["file", "journal", "index", "last name"])
def test_a_set_aside_that_fails_half_way_never_parts_the_file_from_its_journal(tmp_path, monkeypatch, fails):
    path = tmp_path / "spool.db"
    spool_with_a_bad_row(path)
    broken = [True]
    calls = renames(monkeypatch, lambda a, b: broken[0] and (
        b == f"{path}.damaged-1" if fails == "last" else a == f"{path}{fails}"))
    spool = Spool(str(path))
    spool.RETRY_S = spool._retry_at = 0.0
    assert calls and spool.fault == (None if fails == "-shm" else "damaged")
    assert spool.losses.damaged == (0 if fails == "" else 1)
    for n in range(3, 6):  # tried again each time, and it fails again
        spool.enqueue(event(n))
    assert spool.backlog() == 3
    broken[0], tried = False, len(calls)
    assert fails == "-shm" or tried >= 4
    spool.enqueue(event(6))
    assert (spool.fault, spool.held, in_file(spool)) == (None, 0, 4)
    assert (spool.set_aside, spool.losses.damaged, spool.state()) == (1, 1, "damaged")
    spool.db.close()
    assert kept_events(tmp_path) == ["fault-event-000001", "fault-event-000002"]
    assert not list(tmp_path.glob("*-part"))


def dying(real, left):
    def change(*a):
        if not left[0]:
            os._exit(9)
        left[0] -= 1
        return real(*a)
    return change


def start_and_die(path, step):
    """Start an edge's spool in a process of its own that is killed just before its change number `step` of the disk.
    True if it was."""
    pid = os.fork()
    if pid:
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    try:
        left = [step]
        for name in ("rename", "chmod", "pwrite"):
            setattr(os, name, dying(getattr(os, name), left))
        Spool(str(path))
    finally:
        os._exit(0)


@SQLITE_FILE
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.parametrize("then", [None, 0, 1, 2, 3, 4, 5])
def test_an_edge_killed_at_any_step_of_a_set_aside_leaves_one_copy_that_can_be_read(tmp_path, then):
    """`then`: the start after it is killed too, at that step."""
    killed = 0
    for step in range(30):
        folder = tmp_path / str(step)
        folder.mkdir()
        path = folder / "spool.db"
        spool_with_a_bad_row(path)
        (folder / "spool.db-shm").write_bytes(b"\0" * 32768)
        LossRecord(f"{path}.losses")
        if not start_and_die(path, step):
            break
        killed += 1
        if then is not None:
            start_and_die(path, then)
        spool = Spool(str(path))
        spool.enqueue(event(3))
        assert [json.loads(p)["event_id"] for _, p in spool.pending()] == ["fault-event-000003"], step
        spool.db.close()
        assert sorted(p.name for p in folder.glob("*.damaged-*") if not p.name.endswith("-shm")) == [
            "spool.db.damaged-1", "spool.db.damaged-1-wal"], step
        assert kept_events(folder) == ["fault-event-000001", "fault-event-000002"], step
        # each start that was killed between the count and the first rename counts once more; never none
        again = 0 if then is None else 1
        assert 1 <= LossRecord(f"{path}.losses").damaged <= 2 + again, step
    assert killed >= 8  # three modes, the counts and four names


def finished(path):
    spool = Spool(str(path))
    assert (spool.fault, spool.set_aside) == (None, 1)
    spool.db.close()
    return {p.name[len("spool.db.damaged-"):]: p.read_bytes() for p in path.parent.glob("*.damaged-*")
            if p.stat().st_size}


@SQLITE_FILE
@pytest.mark.parametrize("taken", [["1"], ["1", "1-wal"], ["1", "2"], ["1", "2-wal"], ["1", "2-shm"]])
@pytest.mark.parametrize("journal", [True, False])
def test_finishing_a_set_aside_replaces_no_file_that_is_there(tmp_path, taken, journal):
    """An older version in between knows nothing of the `-part`, and may have taken its number for another spool."""
    path = tmp_path / "spool.db"
    others = {name: f"another spool, {name}".encode() * 9 for name in taken}
    for name, content in others.items():
        (tmp_path / f"spool.db.damaged-{name}").write_bytes(content)
    (tmp_path / "spool.db.damaged-1-part").write_bytes(b"the file")
    if journal:
        (tmp_path / "spool.db-wal").write_bytes(b"the journal" * 9)
    free = "2" if len(taken) == 1 or taken[1] == "1-wal" else "3"
    assert finished(path) == {**others, free: b"the file", **({f"{free}-wal": b"the journal" * 9} if journal else {})}


@SQLITE_FILE
@pytest.mark.parametrize("journal_only", [False, True])
def test_a_marker_that_cannot_be_removed_does_not_undo_a_set_aside(tmp_path, monkeypatch, journal_only):
    path, marker = tmp_path / "spool.db", tmp_path / "spool.db.damaged-1-shm"
    spool_with_a_bad_row(path)
    if journal_only:
        path.unlink()
    else:  # not opened, so SQLite makes no index that would take the marker's place
        (tmp_path / "spool.db-wal").unlink()
        path.write_bytes(b"first garbage" * 1000)

    def fails(*_a, **_k):
        raise PermissionError("not now")
    with monkeypatch.context() as m:
        m.setattr(os, "unlink", fails)
        spool = Spool(str(path))
        spool.enqueue(event(3))
    assert (spool.fault, spool.held, in_file(spool), spool.set_aside) == (None, 0, 1, 1)
    assert marker.exists() and marker.stat().st_size == 0
    spool.db.close()
    again = Spool(str(path))
    assert (again.fault, again.backlog(), again.set_aside, again.losses.damaged) == (None, 1, 0, 1)
    again.db.close()
    path.write_bytes(b"garbage" * 1000)  # the marker does not hinder the next set-aside
    assert Spool(str(path)).losses.damaged == 2
    assert (tmp_path / "spool.db.damaged-2").read_bytes() == b"garbage" * 1000


@SQLITE_FILE
def test_without_a_free_number_an_unfinished_set_aside_waits(tmp_path, monkeypatch):
    monkeypatch.setattr(Spool, "MAX_ASIDE", 1)
    path = tmp_path / "spool.db"
    for name in ("spool.db.damaged-1", "spool.db.damaged-1-part"):
        (tmp_path / name).write_bytes(name.encode())
    spool = Spool(str(path))
    spool.RETRY_S = spool._retry_at = 0.0
    spool.enqueue(event(1))
    assert (spool.fault, spool.held, spool.losses.damaged) == ("damaged", 1, 0) and not path.exists()
    assert all((tmp_path / n).read_bytes() == n.encode() for n in ("spool.db.damaged-1", "spool.db.damaged-1-part"))
    (tmp_path / "spool.db.damaged-1").unlink()
    spool.enqueue(event(2))
    assert (spool.fault, spool.held, in_file(spool)) == (None, 0, 2)
    assert (tmp_path / "spool.db.damaged-1").read_bytes() == b"spool.db.damaged-1-part"


@SQLITE_FILE
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.parametrize("taken", [False, True])
def test_an_older_version_that_runs_after_a_kill_loses_no_spool(tmp_path, taken):
    """It takes the first number of which it sees no file, no journal and no index. `taken`: it did so for a number that
    was not reserved. Killed again at every step of the finishing."""
    for step in range(30):
        folder = tmp_path / str(step)
        folder.mkdir()
        path = folder / "spool.db"
        spool_with_a_bad_row(path)
        LossRecord(f"{path}.losses")
        begun = folder / "spool.db.damaged-1-part"
        first = next(n for n in range(30) if not start_and_die(path, n) or begun.exists())
        assert first < 29
        if taken:
            (folder / "spool.db.damaged-1-shm").unlink()
        n = next(n for n in range(1, 11) if not any((folder / f"spool.db.damaged-{n}{p}").exists()
                                                    for p in ("", "-wal", "-shm")))
        assert n == (1 if taken else 2)
        (folder / f"spool.db.damaged-{n}").write_bytes(b"another spool")
        ended = not start_and_die(path, step)
        Spool(str(path)).db.close()
        other = folder / f"spool.db.damaged-{n}"
        assert other.read_bytes() == b"another spool", step
        other.unlink()
        assert kept_events(folder) == ["fault-event-000001", "fault-event-000002"], step
        assert not list(folder.glob("*-part"))
        if ended:
            break
    assert step >= 3


@SQLITE_FILE
def test_a_copy_that_was_not_finished_does_not_take_the_journal_of_a_newer_spool(tmp_path):
    """An older version that ran in between does not know the name, and has started a new file."""
    path = tmp_path / "spool.db"
    killed_edge(path)
    (tmp_path / "spool.db.damaged-1-part").write_bytes(b"garbage" * 1000)
    spool = Spool(str(path))
    assert (spool.fault, spool.backlog(), spool.set_aside, spool.losses.damaged) == (None, 30, 1, 0)
    assert sorted(p.name for p in tmp_path.glob("*.damaged-*")) == ["spool.db.damaged-1"]


@SQLITE_FILE
@pytest.mark.parametrize("gone", [True, False])
def test_an_empty_spool_with_events_in_its_journal_is_damaged(tmp_path, gone):
    path = tmp_path / "spool.db"
    killed_edge(path)
    path.unlink() if gone else path.write_bytes(b"")
    spool = Spool(str(path))
    assert (spool.state(), spool.losses.damaged, spool.backlog()) == ("damaged", 1, 0)
    assert set(range(20, 30)) <= on_disk(tmp_path)
    spool.db.close()
    path.write_bytes(b"")
    (tmp_path / "spool.db-wal").write_bytes(b"\0" * 32)  # a journal without an event is nothing to keep
    assert Spool(str(path)).state() == "ok"


@SQLITE_FILE
def test_a_count_that_could_not_be_kept_is_written_when_there_is_room(tmp_path, monkeypatch):
    """Without waiting for another loss: a restart would forget it, and core would hide as many later losses."""
    real, record = os.pwrite, tmp_path / "s.db.losses"

    def full(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "pwrite", full)
    monkeypatch.setattr(LossRecord, "RETRY_S", 0.0)
    spool = Spool(str(tmp_path / "s.db"), hold_max=1)
    spool.RETRY_S = 0.0
    spool.db.execute("PRAGMA query_only=ON")
    for n in range(41):
        spool.enqueue(event(n))
    assert spool.losses.lost == 40 and LossRecord(str(record)).lost == 0
    monkeypatch.setattr(os, "pwrite", real)
    spool.db.execute("PRAGMA query_only=OFF")
    spool.enqueue(event(50))
    assert spool.losses.saved and LossRecord(str(record)).lost == 40


def test_a_count_that_failed_is_not_tried_at_every_event(tmp_path, monkeypatch, caplog):
    tries = []

    def part(fd, body, at):
        tries.append(1)
        return 3

    monkeypatch.setattr(os, "pwrite", part)
    record = LossRecord(str(tmp_path / "losses"))
    for _ in range(5):
        record.retry()
    assert LossRecord.RETRY_S == 5.0  # as docs/DEPLOYMENT.md says
    assert len(tries) == 1 and not record.saved and "cannot be kept" in caplog.text
    record._retry_at = 0.0
    record.retry()
    assert len(tries) == 2


def test_a_cloned_disk_with_a_new_number_does_not_bring_the_old_losses(tmp_path):
    path = str(tmp_path / "losses")
    record = LossRecord(path)
    record.bind(11)
    record.add(lost=500, damaged=2)
    again = LossRecord(path)
    again.bind(11)
    again.bind(0)  # no number: nothing is known about the install
    assert (again.lost, again.damaged) == (500, 2)
    clone = LossRecord(path)
    clone.add(damaged=1)  # its spool was damaged when it was opened, before the number is known
    clone.bind(22)
    clone.add(lost=3)
    assert (clone.lost, clone.damaged) == (3, 1)
    kept = LossRecord(path)
    assert (kept.lost, kept.damaged, kept.instance) == (3, 1, 22)


def test_a_count_without_a_number_is_taken_over_and_the_number_is_kept_at_once(tmp_path):
    path = tmp_path / "losses"
    path.write_text('{"lost": 5, "damaged": 1}')
    record = LossRecord(str(path))
    assert record.instance == LossRecord(None).instance == 0
    record.bind(11)
    assert (record.lost, record.damaged) == (5, 1) and LossRecord(str(path)).instance == 11
    record.add(lost=2, damaged=1)  # since the start, so they belong to whatever number comes
    record.bind(22)
    record.bind(33)
    assert (record.lost, record.damaged) == (7, 2)


def test_the_node_ties_the_count_to_its_install(tmp_path):
    for instance, total in ((11, 7), (11, 14), (22, 7)):
        spool = Spool(str(tmp_path / "s.db"))
        EdgeNode("n1", [], PrivacyFilter(PrivacyPolicy("production"), "n1"), spool, MemoryTransport(),
                 instance=instance)
        spool.losses.add(lost=7)
        assert spool.losses.lost == total


@SQLITE_FILE
def test_masked_activity_changes_none_of_the_new_numbers(tmp_path):
    seen = []
    for name, zone in (("quiet", None), ("busy", "neighbor_masked")):
        (tmp_path / name).mkdir()
        extra = [Probe("m", zone=zone)] if zone else []
        node = edge(tmp_path / name / "spool.db", Probe("a"), *extra, masked=("neighbor_masked",), hold_max=20)
        node.spool.db.execute("PRAGMA query_only=ON")
        ticks(node, 0, 50)
        meta = node._status_event(T0, started=False, backlog=node.spool.backlog()).metadata
        seen.append({k: meta[k] for k in ("spool_held", "spool_fault", "events_lost", "spool_damaged", "spool_backlog",
                                          "spool_evicted", "privacy_dropped")})
    assert seen[0] == seen[1] and seen[0]["spool_held"] == 20 and seen[0]["events_lost"] == 30


def test_the_new_keys_are_closed():
    kinds = EVENT_TYPES["node.status"]
    assert kinds["spool_fault"] == {"ok", "full", "unwritable", "damaged"}
    assert {kinds[k] for k in ("spool_held", "events_lost", "spool_damaged")} == {"number"}
    good = {"remote_settings": False, "commands_refused": 0}
    assert violation(event(1, kind="node.status", **good, spool_fault="full").to_dict()) is None
    assert violation(event(1, kind="node.status", **good, spool_fault="/data/spool.db").to_dict())
    assert violation(event(1, kind="node.status", **good, events_lost="many").to_dict())


@SQLITE_FILE
def test_the_edge_process_starts_on_a_damaged_spool_and_reports_it(tmp_path, monkeypatch):
    path = tmp_path / "spool.db"
    path.write_bytes(b"garbage" * 1000)
    seen = []

    class Transport(MemoryTransport):
        def __init__(self, *a, **kw):
            super().__init__()

        def publish(self, topic, payload, token=None):
            seen.append(json.loads(payload))
            if len(seen) == 5:
                signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(edge_main, "MqttTransport", Transport)
    monkeypatch.setattr(edge_main, "FLUSH_EVERY_S", 0.001)
    monkeypatch.setattr(sys, "argv", ["edge"])
    monkeypatch.setenv("SW_SPOOL_PATH", str(path))
    monkeypatch.setenv("SW_SIM_SPEED", "100000")
    previous = signal.getsignal(signal.SIGTERM)
    try:
        edge_main.main()
    finally:
        signal.signal(signal.SIGTERM, previous)
    (status, *_) = [e["metadata"] for e in seen if e["event_type"] == "node.status"]
    assert status["spool_fault"] == "damaged" and status["spool_damaged"] == 1 and status["spool_held"] == 0
    assert (tmp_path / "spool.db.damaged-1").read_bytes() == b"garbage" * 1000


def test_a_restart_record_that_cannot_be_written_leaves_no_file_behind(tmp_path, monkeypatch):
    from signalweave_edge import restart_guard

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(restart_guard.json, "dump", full)
    guard = restart_guard.RestartGuard(str(tmp_path / "r"))
    guard.begin(T0)
    guard.mark_started(T0)
    assert list(tmp_path.iterdir()) == []


# -- what a node lost, at core ---------------------------------------------------------------------------
_n = [0]


def report(core, received, node="n1", stamp=None, **meta):
    _n[0] += 1
    e = event(_n[0], node, sensor=f"{node}-supervisor", kind="node.status", when=stamp or received,
              **{"remote_settings": False, "commands_refused": 0, "instance": 7, "boot": 1, "seq": _n[0], **meta})
    assert core.ingest(json.dumps(e.to_dict()), received) == "accepted"


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def lost(core, now):
    return {i["node"]: (i["lost"], i["damaged"]) for i in recent_losses(core, now)}


def test_a_loss_stays_when_the_backlog_clears_and_the_node_restarts(core):
    report(core, T0, spool_backlog=100_000, events_lost=0, spool_damaged=0)
    assert lost(core, T0) == {}
    report(core, T0 + timedelta(minutes=5), spool_backlog=100_000, events_lost=40, spool_damaged=0)
    report(core, T0 + timedelta(minutes=10), spool_backlog=0, events_lost=40, spool_damaged=0)
    report(core, T0 + timedelta(minutes=15), boot=2, seq=1, started=True, spool_backlog=0, events_lost=40)
    assert lost(core, T0 + timedelta(minutes=15)) == {"n1": (40, 0)}


def test_a_loss_ends_seven_days_after_the_last_one(core):
    report(core, T0, events_lost=40)
    later = T0 + timedelta(days=5)
    report(core, later, events_lost=45, spool_damaged=1)
    assert lost(core, later) == {"n1": (45, 1)}
    assert lost(core, later + LOSS_SHOWN) == {"n1": (45, 1)}
    assert lost(core, later + LOSS_SHOWN + timedelta(seconds=1)) == {}
    new = later + timedelta(days=30)
    report(core, new, events_lost=47, spool_damaged=1)
    assert lost(core, new) == {"n1": (2, 0)}  # only what is new; the old loss is over


def test_the_two_kinds_of_loss_end_apart(core):
    assert LOSS_SHOWN == timedelta(days=7)  # as docs/DEPLOYMENT.md and the fix texts say
    report(core, T0, spool_damaged=1)
    assert lost(core, T0) == {"n1": (0, 1)}  # damage alone is reported too
    report(core, T0 + timedelta(days=5), events_lost=4, spool_damaged=1)
    assert lost(core, T0 + timedelta(days=8)) == {"n1": (4, 0)}


def test_a_total_that_fell_while_the_other_rose_is_not_a_new_loss(core):
    report(core, T0, events_lost=30, spool_damaged=0)
    report(core, T0, events_lost=10, spool_damaged=1)
    report(core, T0, events_lost=30, spool_damaged=1)
    assert lost(core, T0) == {"n1": (30, 1)}


def test_the_same_totals_again_write_nothing_and_few_installs_are_remembered(core):
    def note(install):
        with core.db:
            note_losses(core, {"node_id": "n1", "metadata": {"events_lost": 4, "instance": install}}, T0)

    note(1)
    before = core.db.execute("SELECT value FROM settings WHERE key='node_losses:n1'").fetchone()
    if core.storage.name == "sqlite":
        writes = core.db.total_changes
        note(1)
        assert core.db.total_changes == writes
    assert core.db.execute("SELECT value FROM settings WHERE key='node_losses:n1'").fetchone() == before
    for install in range(2, 12):
        note(install)
    (value,) = core.db.execute("SELECT value FROM settings WHERE key='node_losses:n1'").fetchone()
    assert [s[0] for s in json.loads(value)["seen"]] == list(range(4, 12))


def test_the_nodes_own_clock_plays_no_part(core):
    report(core, T0, stamp=datetime(1970, 1, 1, tzinfo=timezone.utc), events_lost=3)
    assert lost(core, T0 + timedelta(days=6)) == {"n1": (3, 0)}


def test_core_clock_set_back_does_not_hide_a_loss(core):
    report(core, T0, events_lost=3)
    assert lost(core, T0 - timedelta(days=20)) == {"n1": (3, 0)}


class TwoClocks:
    """Core's wall clock, which can be set, and the time since the machine started, which cannot."""
    def __init__(self, core, now):
        self.now, self.ticks = now, 500.0
        self.watch = LossClock(core, lambda: self.ticks)
        self.watch.check(now)

    def run(self, **time):
        by = timedelta(**time)
        self.now, self.ticks = self.now + by, self.ticks + by.total_seconds()
        self.watch.check(self.now)

    def set(self, **by):
        self.now += timedelta(**by)
        self.watch.check(self.now)


@pytest.mark.parametrize("wrong", [-10, 400, -20_000])
def test_a_loss_noted_with_a_wrong_clock_is_shown_for_seven_days_once_it_is_right(core, wrong):
    clock = TwoClocks(core, T0 + timedelta(days=wrong))
    clock.run(hours=1)
    report(core, clock.now, events_lost=3, spool_damaged=1)
    clock.run(hours=1)
    clock.set(days=-wrong)
    assert lost(core, clock.now) == {"n1": (3, 1)}
    clock.run(days=6, hours=22)
    assert lost(core, clock.now) == {"n1": (3, 1)}
    clock.run(hours=2)
    assert lost(core, clock.now) == {}


def test_a_loss_from_before_a_restart_keeps_its_time_unless_it_is_ahead(core):
    report(core, T0 - timedelta(days=3), events_lost=3)
    report(core, T0 + timedelta(days=400), "n2", events_lost=4)
    clock = TwoClocks(core, T0)
    report(core, T0, "n3", events_lost=5)
    clock.set(minutes=2)
    assert lost(core, clock.now + timedelta(days=4, minutes=-1)) == {"n2": (4, 0), "n3": (5, 0)}
    assert lost(core, clock.now + timedelta(days=7)) == {"n2": (4, 0), "n3": (5, 0)}
    assert lost(core, clock.now + timedelta(days=7, seconds=1)) == {}


def test_a_loss_from_before_the_start_does_not_follow_a_clock_that_goes_wrong_and_back(core):
    report(core, T0 - timedelta(days=3), events_lost=3)
    clock = TwoClocks(core, T0)
    clock.set(days=30)
    clock.set(days=-30)
    assert lost(core, T0 + timedelta(days=4)) == {"n1": (3, 0)}
    assert lost(core, T0 + timedelta(days=4, seconds=1)) == {}


def test_the_time_since_the_start_of_the_machine_only_rises():
    first = storagewatch._since_boot()
    assert 0 < first <= storagewatch._since_boot()


def test_a_clock_that_is_set_twice_and_one_that_drifts(core):
    clock = TwoClocks(core, T0)
    report(core, clock.now, events_lost=3)
    clock.set(days=30)
    clock.run(minutes=1)
    clock.set(days=-30)
    assert lost(core, T0 + timedelta(days=7)) == {"n1": (3, 0)}
    assert lost(core, T0 + timedelta(days=7, seconds=1)) == {}
    before = core.db.execute("SELECT value FROM settings WHERE key='node_losses:n1'").fetchone()
    for _ in range(10):
        clock.set(seconds=60)  # never more than that at once: not a clock that was set
    assert core.db.execute("SELECT value FROM settings WHERE key='node_losses:n1'").fetchone() == before


@SQLITE_FILE
def test_a_correction_that_cannot_be_stored_is_made_later(core):
    clock = TwoClocks(core, T0 - timedelta(days=10))
    report(core, clock.now, events_lost=3)
    core.db.execute("PRAGMA query_only=ON")
    with pytest.raises(sqlite3.OperationalError):
        clock.set(days=10)
    core.db.execute("PRAGMA query_only=OFF")
    clock.run(seconds=1)
    assert lost(core, clock.now) == {"n1": (3, 0)}


@SQLITE_FILE
def test_a_correction_that_fails_for_one_node_is_not_made_twice_for_the_others(core):
    clock = TwoClocks(core, T0)
    report(core, clock.now, events_lost=3)
    report(core, clock.now, "n2", events_lost=4)
    core.db.execute("CREATE TRIGGER no BEFORE INSERT ON settings WHEN NEW.key='node_losses:n2' "
                    "BEGIN SELECT RAISE(ABORT, 'no'); END")
    clock.run(minutes=10)  # so that a time moved once is still among those noted since the start
    with pytest.raises(sqlite3.DatabaseError):
        clock.set(seconds=90)
    core.db.execute("DROP TRIGGER no")
    clock.run(seconds=100)
    at = {json.dumps(json.loads(v)["lost"][1]) for v, in core.db.execute(
        "SELECT value FROM settings WHERE key LIKE 'node_losses:%'")}
    assert at == {json.dumps(format_ts(T0 + timedelta(seconds=90)))}


@SQLITE_FILE
def test_a_loss_noted_while_a_correction_waits_is_not_moved_by_it(core):
    clock = TwoClocks(core, T0)
    report(core, clock.now, events_lost=3)
    clock.run(minutes=10)
    core.db.execute("PRAGMA query_only=ON")
    with pytest.raises(sqlite3.OperationalError):
        clock.set(seconds=-90)
    core.db.execute("PRAGMA query_only=OFF")
    report(core, clock.now, "n2", events_lost=4)  # by the corrected clock, which reads a time from before the step
    clock.run(seconds=1)
    at = {k[-2:]: json.loads(v)["lost"][1] for k, v in core.db.execute(
        "SELECT key, value FROM settings WHERE key LIKE 'node_losses:%'")}
    assert at == {"n1": format_ts(T0 - timedelta(seconds=90)), "n2": format_ts(T0 + timedelta(seconds=510))}


@SQLITE_FILE
def test_a_loss_report_is_not_stored_without_the_loss(core, monkeypatch):
    """Whatever fails, the node is not told that its report is stored, and offers the same one again. It may be its
    last."""
    last = event(1, "n2", sensor="n2-supervisor", kind="node.status", when=T0, remote_settings=False,
                 commands_refused=0, instance=7, boot=1, seq=1, events_lost=4)
    topic, payload = "signalweave/v1/n2/events", json.dumps(last.to_dict())
    clock = TwoClocks(core, T0)
    report(core, clock.now, events_lost=3)
    clock.run(minutes=10)

    def fails(*_a):
        raise error(sqlite3.SQLITE_IOERR_WRITE)
    with monkeypatch.context() as m:  # the clock cannot be corrected first
        m.setattr(clock.watch, "_move", fails)
        clock.now -= timedelta(seconds=90)
        with pytest.raises(sqlite3.OperationalError):
            handle(core, topic, payload, clock.now)
    core.db.rollback()
    with monkeypatch.context() as m:  # the loss itself cannot be written
        m.setattr(storagewatch, "_stored", fails)
        m.setattr(storagewatch.LossClock, "check", lambda *_a: None)
        with pytest.raises(sqlite3.OperationalError):
            handle(core, topic, payload, clock.now)
    core.db.rollback()
    assert core.db.execute("SELECT COUNT(*) FROM events WHERE node_id='n2'").fetchone() == (0,)
    assert json.loads(handle(core, topic, payload, clock.now)[1])["outcome"] == "accepted"
    assert not core.db.in_transaction and lost(core, clock.now)["n2"] == (4, 0)
    assert json.loads(handle(core, topic, payload, clock.now)[1])["outcome"] == "duplicate"
    assert lost(core, clock.now)["n2"] == (4, 0)


@SQLITE_FILE
def test_a_loss_is_not_noted_by_a_clock_whose_correction_cannot_be_stored(core, monkeypatch):
    clock = TwoClocks(core, T0)
    report(core, clock.now, events_lost=3)
    clock.run(minutes=10)

    def fails(*_a):
        raise error(sqlite3.SQLITE_IOERR_WRITE)
    with monkeypatch.context() as m:
        m.setattr(clock.watch, "_move", fails)
        with pytest.raises(sqlite3.OperationalError):
            clock.set(seconds=-90)
        with pytest.raises(sqlite3.OperationalError):
            report(core, clock.now, "n2", events_lost=4)
    clock.run(minutes=1)
    report(core, clock.now, "n2", events_lost=4)  # the node's next report has the same total
    assert lost(core, clock.now) == {"n1": (3, 0), "n2": (4, 0)}


def test_an_old_report_that_comes_late_is_not_a_second_loss(core):
    report(core, T0, events_lost=30)
    report(core, T0 + timedelta(minutes=1), events_lost=10)
    report(core, T0 + timedelta(minutes=2), events_lost=30)
    assert lost(core, T0 + timedelta(minutes=2)) == {"n1": (30, 0)}


def test_a_new_install_starts_from_zero_and_two_installs_are_not_mixed(core):
    for m, (install, total) in enumerate([(7, 5), (8, 2), (7, 5), (8, 2), (7, 5), (8, 3)]):
        report(core, T0 + timedelta(minutes=m), instance=install, events_lost=total)
    assert lost(core, T0 + timedelta(minutes=9)) == {"n1": (8, 0)}


def test_a_report_without_the_totals_or_from_another_sensor_changes_nothing(core):
    report(core, T0)
    e = event(1, sensor="cam", kind="node.status", remote_settings=False, commands_refused=0, events_lost=9)
    assert core.ingest(json.dumps(e.to_dict()), T0) == "accepted"
    assert lost(core, T0) == {}
    core.db.execute(core.storage.upsert_setting_sql, ("node_losses:n1", "not json"))
    core.db.commit()
    assert lost(core, T0) == {}
    with core.db:
        note_losses(core, {"node_id": "n1", "metadata": {"events_lost": 4, "instance": 1}}, T0)
    assert lost(core, T0) == {"n1": (4, 0)}


def test_a_forgotten_node_is_left_out_until_it_returns(core):
    report(core, T0, events_lost=3)
    now = T0 + timedelta(hours=2)
    Attention(core).forget("n1", now, "admin")
    assert lost(core, now) == {}
    report(core, now, events_lost=3)
    assert lost(core, now) == {"n1": (3, 0)}


def test_the_texts_are_fixed_with_one_and_many():
    one, many, broken = advisories.loss_items([{"node": "a", "lost": 1, "damaged": 0},
                                               {"node": "b", "lost": 12, "damaged": 2}])
    assert "lost 1 event that" in one["text"] and "It cannot be recovered" in one["text"]
    assert "lost 12 events that" in many["text"] and "They cannot be recovered" in many["text"]
    assert "damaged 2 times" in broken["text"] and broken["cause"] == "spool_damaged"
    assert "{" not in one["text"] + many["text"] + broken["text"]


def test_a_node_that_cannot_write_is_named_unless_it_is_silent():
    say = [{"node_id": n, "spool_fault": f, "spool_held": h} for n, f, h in (
        ("a", "full", 4), ("b", "unwritable", None), ("c", "ok", 0), ("d", "damaged", 0), ("e", "damaged", 3),
        ("f", None, None), ("g", "full", 1))]
    got = advisories.node_storage(say, {"g"})
    assert [i["node"] for i in got] == ["a", "b", "e"] and "(4 now)" in got[0]["text"]


def test_the_diagnostic_says_what_was_lost(core):
    report(core, T0, events_lost=3, spool_damaged=1, spool_fault="full", spool_held=12)
    lines = {i["code"]: i["text"] for i in nodecare.diagnostic(core, "n1", T0, T0)["lines"]}
    assert "lost 3 events" in lines["events_lost"] and "held 12 events" in lines["node_storage"]
    assert "1 damaged spool" in lines["spool_damaged"] and "server_storage" not in lines


# -- the server's own store ------------------------------------------------------------------------------
class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def error(code, kind=sqlite3.OperationalError):
    exc = kind("x")
    exc.sqlite_errorcode = code
    return exc


@pytest.mark.parametrize("exc, kind", [
    (error(sqlite3.SQLITE_FULL), "unwritable"), (error(sqlite3.SQLITE_IOERR_WRITE), "unwritable"),
    (error(sqlite3.SQLITE_READONLY), "unwritable"), (sqlite3.OperationalError("?"), "unwritable"),
    (error(sqlite3.SQLITE_BUSY), "busy"), (error(sqlite3.SQLITE_BUSY_SNAPSHOT), "busy"),
    (error(sqlite3.SQLITE_LOCKED), "busy"), (error(sqlite3.SQLITE_CORRUPT, sqlite3.DatabaseError), "damaged"),
    (error(sqlite3.SQLITE_NOTADB, sqlite3.DatabaseError), "damaged"), (StoredStateUnreadable("x"), "damaged"),
    (error(sqlite3.SQLITE_ERROR), "software"),
    (sqlite3.OperationalError("Could not decode to UTF-8 column 'body' with text 'x'"), "damaged")])
def test_what_an_error_of_the_store_means(exc, kind):
    assert sqlite_fault_kind(exc) == kind


@SQLITE_FILE
def test_a_statement_that_does_not_fit_is_not_a_full_disk(core, monkeypatch):
    """It is not the event's fault either: the event is not confirmed and not rejected."""
    watch = StorageWatch(core, Clock())
    with pytest.raises(sqlite3.OperationalError) as wrong:
        core.db.execute("SELECT no_such_column FROM events")
    assert core.storage.is_fault(wrong.value) and not watch.failed(wrong.value) and watch.fault is None

    def bug(self, *a):
        self.db.execute("SELECT no_such_column FROM events")

    monkeypatch.setattr(Attention, "evaluate", bug)
    with pytest.raises(sqlite3.OperationalError):
        storagewatch.attention(core, T0)


def test_the_watch_tells_the_api_and_ends_when_an_event_is_stored(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    assert not watch.failed(ValueError("the event's fault")) and watch.fault is None
    assert watch.failed(store_error("full")) and watch.fault == "unwritable"
    watch.check()
    assert stored_fault(core) == "unwritable"
    watch.stored()
    watch.check()
    assert watch.fault is None and stored_fault(core) is None


def test_the_watch_recovers_without_an_event_when_writing_works_for_two_minutes(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    watch.failed(store_error("io"))
    for _ in range(11):
        watch.check()
        clock.now += 10
    assert watch.fault == "unwritable"  # 110 s
    clock.now += 10
    watch.check()
    watch.check()
    assert watch.fault is None and stored_fault(core) is None


def test_a_damaged_database_that_takes_one_event_is_still_damaged(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    watch.failed(store_error("damaged"))
    watch.stored()
    watch.failed(store_error("full"))
    assert watch.fault == "damaged"


def test_a_lock_is_a_fault_only_when_it_lasts(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    assert watch.failed(store_error("busy")) and watch.fault is None
    watch.stored()
    clock.now += 100
    watch.failed(store_error("busy"))
    clock.now += 59
    watch.failed(store_error("busy"))
    assert watch.fault is None
    clock.now += 1
    watch.failed(store_error("busy"))
    assert watch.fault == "unwritable"


def test_failures_a_minute_apart_are_one_lock(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    watch.failed(store_error("busy"))
    clock.now += 60
    watch.failed(store_error("busy"))
    assert watch.fault == "unwritable"


@SQLITE_FILE
def test_a_failed_write_is_rolled_back_and_the_store_is_tried_every_ten_seconds(core, caplog):
    clock = Clock()
    watch = StorageWatch(core, clock)
    core.db.execute("INSERT INTO settings VALUES ('half', 'done')")
    watch.failed(error(sqlite3.SQLITE_FULL))
    assert not core.db.in_transaction
    watch.check()
    core.db.execute("DELETE FROM settings WHERE key='storage_fault'")
    core.db.commit()
    clock.now += 9
    watch.check()
    assert stored_fault(core) is None
    clock.now += 1
    watch.check()
    assert stored_fault(core) == "unwritable"
    core.db.execute("PRAGMA query_only=ON")
    clock.now += 10
    watch.check()
    assert "the storage check failed" not in caplog.text  # it is the fault that is known already


def test_a_bug_in_the_check_is_logged_and_does_not_stop_core(core, monkeypatch, caplog):
    def bug(lock):
        raise KeyError("x")

    monkeypatch.setattr(core.storage, "begin_write", bug)
    StorageWatch(core, Clock()).check()
    assert "the storage check failed" in caplog.text


def test_two_locks_far_apart_are_not_one_long_one(core, store_error):
    clock = Clock()
    watch = StorageWatch(core, clock)
    assert watch.failed(store_error("busy"))
    clock.now += 7200
    assert watch.failed(store_error("busy"))
    assert watch.fault is None


@SQLITE_FILE
def test_a_row_left_by_an_earlier_core_is_cleared_and_one_that_cannot_be_written_is_tried_again(core):
    core.db.execute(core.storage.upsert_setting_sql, ("storage_fault", "damaged"))
    core.db.commit()
    clock = Clock()
    watch = StorageWatch(core, clock)
    watch.check()
    assert stored_fault(core) is None
    core.db.execute("PRAGMA query_only=ON")
    watch.failed(error(sqlite3.SQLITE_FULL))
    watch.check()
    assert watch.fault == "unwritable" and stored_fault(core) is None
    core.db.execute("PRAGMA query_only=OFF")
    clock.now += watch.PROBE_S
    watch.check()
    assert stored_fault(core) == "unwritable"


def heartbeats(core, at, nodes=("n1", "n2")):
    for node in nodes:
        report(core, at, node)


def causes(out):
    return {(g["node"], i["cause"]) for g in out["nodes"] for i in g["issues"]}


@SQLITE_FILE
def test_no_node_is_blamed_for_a_store_that_fails_nor_after_it(core):
    heartbeats(core, T0)
    out, fault = storagewatch.attention(core, T0 + timedelta(minutes=1))
    assert fault is None and causes(out) == set()
    core.db.execute("PRAGMA query_only=ON")
    out, fault = storagewatch.attention(core, T0 + timedelta(hours=1))
    assert fault == "unwritable" and causes(out) == set()
    core.db.execute("PRAGMA query_only=OFF")
    watch = StorageWatch(core, Clock())  # only the events cannot be stored: core says so in the settings
    watch.failed(error(sqlite3.SQLITE_CORRUPT, sqlite3.DatabaseError))
    watch.check()
    out, fault = storagewatch.attention(core, T0 + timedelta(hours=2))
    assert fault == "damaged" and causes(out) == set()
    core.db.execute("DELETE FROM settings WHERE key='storage_fault'")
    core.db.commit()
    now = T0 + timedelta(hours=2, minutes=1)
    out, fault = storagewatch.attention(core, now)
    assert fault is None and causes(out) == set() and out["status"] == "checking"
    heartbeats(core, now)
    assert storagewatch.attention(core, now + timedelta(seconds=30))[0]["status"] == "clear"


@SQLITE_FILE
def test_a_busy_store_gives_the_last_list_and_blames_nothing(core, monkeypatch):
    heartbeats(core, T0)

    def busy(self, *a):
        self.db.execute("UPDATE settings SET value='x' WHERE key='none'")  # a transaction is open
        raise error(sqlite3.SQLITE_BUSY)

    monkeypatch.setattr(Attention, "evaluate", busy)
    out, fault = storagewatch.attention(core, T0)
    assert fault is None and out["nodes_seen"] == 2 and not core.db.in_transaction

    def bug(self, *a):
        raise KeyError("x")

    monkeypatch.setattr(Attention, "evaluate", bug)
    with pytest.raises(KeyError):
        storagewatch.attention(core, T0)


def test_low_space_is_said_before_writes_fail():
    assert advisories.disk_low(None, 100) == [] and advisories.disk_low(100, 100) == []
    (item,) = advisories.disk_low(99_900_000, 1_000_000_000)
    assert item["cause"] == "disk_low" and "99 MB left" in item["text"] and item["severity"] == "warning"
    assert advisories.disk_warn_bytes({}) == 1_024_000_000
    assert advisories.disk_warn_bytes({"SW_DISK_WARN_MB": "50"}) == 50_000_000


def test_home_assistant_counts_the_new_advisories(core, monkeypatch):
    from zoneinfo import ZoneInfo
    now = datetime.now(timezone.utc)
    report(core, now, events_lost=3)
    monkeypatch.setattr(type(core.storage), "free_bytes", lambda self: 5_000_000)
    states = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert states["signalweave/v1/state/advisories"] == "2"
    assert states["signalweave/v1/state/needs_attention"] == "ON"
    assert not any("n1" in t + p for t, p in states.items())


@SQLITE_FILE
def test_deleting_lowers_the_size_in_use_and_not_the_size_of_the_file(tmp_path):
    core = CoreService(str(tmp_path / "core.db"))
    core.throwaway_data()
    for n in range(2000):
        core.ingest(json.dumps(event(n, when=T0 + timedelta(seconds=n)).to_dict()), T0 + timedelta(hours=1))
    before = core.storage_stats()
    core.delete_events(T0, "admin", since="2026-01-01T00:00:00Z", until="2027-01-01T00:00:00Z")
    after = core.storage_stats()
    assert after["database_bytes"] >= before["database_bytes"] > 1_000_000
    assert after["used_bytes"] < before["used_bytes"] / 4
    assert after["used_bytes"] + after["reusable_bytes"] == after["database_bytes"]
    assert after["free_disk_bytes"] > 0
    core.close()


def test_a_store_that_cannot_tell_free_pages_reports_its_whole_size(core, monkeypatch):
    monkeypatch.setattr(type(core.storage), "reusable_bytes", lambda self: None)  # as PostgreSQL
    monkeypatch.setattr(type(core.storage), "free_bytes", lambda self: None)
    stats = core.storage_stats()
    assert stats["used_bytes"] == stats["database_bytes"] > 0
    assert stats["reusable_bytes"] is None and stats["free_disk_bytes"] is None


def test_postgresql_errors_are_told_apart():
    psycopg = pytest.importorskip("psycopg")
    from signalweave_core.storage_pg import PgStorage
    store = object.__new__(PgStorage)
    errors = psycopg.errors
    assert store.fault_kind(errors.DiskFull()) == "unwritable"
    assert store.fault_kind(errors.ReadOnlySqlTransaction()) == "unwritable"
    assert store.fault_kind(errors.DataCorrupted()) == "damaged"
    assert store.fault_kind(errors.IndexCorrupted()) == "damaged"
    assert store.fault_kind(errors.UndefinedTable()) == "software"
    assert store.fault_kind(errors.LockNotAvailable()) == store.fault_kind(errors.DeadlockDetected()) == "busy"
    assert store.reusable_bytes() is None and store.free_bytes() is None


# -- core's process --------------------------------------------------------------------------------------
@SQLITE_FILE
def test_core_is_ready_only_while_it_can_store_and_comes_back_by_itself(tmp_path, monkeypatch):
    mqtt = pytest.importorskip("paho.mqtt.client")
    ready, seen, now = tmp_path / "ready", {}, datetime.now(timezone.utc)
    published = []

    def message(n):
        e = event(n, when=now)
        return SimpleNamespace(topic="signalweave/v1/n1/events", payload=json.dumps(e.to_dict()).encode())

    class Client:
        turn = 0

        def __init__(self, *a, **kw):
            pass

        def __getattr__(self, name):
            return lambda *a, **kw: None

        def publish(self, topic, payload, **kw):
            published.append(json.loads(payload)["event_id"])

        def is_connected(self):
            return True

        def loop(self, timeout):
            self.turn += 1
            core = seen["core"]
            if self.turn == 1:
                self.on_connect(self)
                self.on_subscribe(self)
                self.on_message(self, None, message(1))
            elif self.turn == 2:
                seen["at first"] = ready.exists()
                core.db.execute("PRAGMA query_only=ON")
                self.on_message(self, None, message(2))
                seen["at once"] = ready.exists()
            elif self.turn == 3:
                seen["in the fault"] = ready.exists()
                core.db.execute("PRAGMA query_only=OFF")
                self.on_message(self, None, message(2))  # offered again, as an edge does
                seen["after"] = ready.exists()
            elif self.turn == 5:
                seen["row"] = stored_fault(core)
                seen["cameras"] = cameras.load(core)
                seen["loss ends"] = lost(core, now + timedelta(days=8)) == {}
                signal.raise_signal(signal.SIGTERM)
            return mqtt.MQTT_ERR_SUCCESS

    class Core(CoreService):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            seen["core"] = self
            report(self, now + timedelta(days=400), "n9", events_lost=1)  # by a clock that was wrong
            assert lost(self, now + timedelta(days=8)) == {"n9": (1, 0)}

    monkeypatch.setattr(mqtt, "Client", Client)
    monkeypatch.setattr(mqtt_ingest, "CoreService", Core)
    monkeypatch.setattr(mqtt_ingest, "READY_FILE", ready)
    monkeypatch.setenv("SW_DB_PATH", str(tmp_path / "core.db"))
    previous = signal.getsignal(signal.SIGTERM)
    try:
        with pytest.raises(SystemExit):
            mqtt_ingest.main()
    finally:
        signal.signal(signal.SIGTERM, previous)
    del seen["core"]
    assert seen == {"at first": True, "at once": False, "in the fault": False, "after": True, "row": None,
                    "cameras": {"full": False, "cameras": []}, "loss ends": True}
    assert published == ["fault-event-000001", "fault-event-000002"]  # the failed try was not confirmed
    assert not ready.exists()


@pytest.mark.parametrize("name", ["SW_DISK_WARN_MB", "SW_DB_WARN_MB"])
def test_a_limit_that_is_no_number_is_refused_before_anything_starts(tmp_path, monkeypatch, name):
    pytest.importorskip("paho.mqtt.client")
    monkeypatch.setattr(mqtt_ingest, "READY_FILE", tmp_path / "ready")
    monkeypatch.setenv("SW_DB_PATH", str(tmp_path / "core.db"))
    monkeypatch.setenv(name, "1.5")
    with pytest.raises(ValueError, match="1.5"):
        mqtt_ingest.main()
    assert not (tmp_path / "core.db").exists()


def test_the_sweep_warns_of_low_space_by_the_limit_it_is_given(core, monkeypatch, caplog):
    monkeypatch.setattr(type(core.storage), "free_bytes", lambda self: 5_000_000)
    assert mqtt_ingest.sweep(core, T0, 10**12, 0, 5_000_000) == 0 and "SW_DISK_WARN_MB" not in caplog.text
    assert mqtt_ingest.sweep(core, T0, 10**12, 0, 5_000_001) == 0 and "SW_DISK_WARN_MB" in caplog.text


# -- the API ---------------------------------------------------------------------------------------------
@pytest.fixture
def api(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "core.db"), profile="production")
    report(core, now - timedelta(minutes=1), events_lost=40, spool_damaged=1, spool_fault="full", spool_held=9)
    store = AuthStore(str(tmp_path / "auth.db"))
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False, metrics_token="tok",
                     db_warn_bytes=1_000_000)

    def login(role):
        c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
        return c

    yield SimpleNamespace(app=app, login=login, core=core, now=now, new=lambda: TestClient(
        app, base_url="http://localhost", raise_server_exceptions=False))
    core.close()


def shown(client):
    r = client.get("/api/attention")
    assert r.status_code == 200, r.text
    return {a["cause"]: a for a in r.json()["advisories"]}


def test_operators_see_a_loss_and_viewers_see_what_they_saw_before(api):
    seen = shown(api.login("operator"))
    assert set(seen) == {"events_lost", "spool_damaged", "node_storage"}
    assert "lost 40 events" in seen["events_lost"]["text"] and seen["events_lost"]["node"] == "n1"
    viewer = api.login("viewer")
    assert shown(viewer) == {}
    text = viewer.get("/api/attention").text
    assert "40" not in json.dumps(viewer.get("/api/attention").json()["advisories"]) and "spool" not in text
    assert viewer.get("/api/storage").status_code == 403


NOT_NOW = "This is not available now. Try again later, or ask the person who looks after the server."


@SQLITE_FILE
def test_a_deletion_whose_clean_up_fails_does_not_say_that_nothing_was_done(api, monkeypatch):
    admin = api.login("admin")

    def full(self):
        raise error(sqlite3.SQLITE_FULL)

    monkeypatch.setattr(CoreService, "_truncate_wal_after_delete", full)
    r = admin.post("/api/delete", json={"since": "2020-01-01T00:00:00Z", "until": "2030-01-01T00:00:00Z",
                                        "prefix": "", "confirm": "delete"}, headers=H)
    assert r.status_code == 503, r.text
    assert api.core.db.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)  # it was done
    text = r.json()["detail"]
    assert "may have been done" in text and "look before you try again" in text and "cannot be done" not in text
    assert "journal" in text


@SQLITE_FILE
def test_who_is_not_signed_in_is_not_told_about_the_store(api, monkeypatch):
    """Whatever fails: the accounts, the events, or the look for a session."""
    from signalweave_api.auth import AuthStore
    for code, kind in ((sqlite3.SQLITE_FULL, sqlite3.OperationalError), (sqlite3.SQLITE_BUSY, sqlite3.OperationalError),
                       (sqlite3.SQLITE_CORRUPT, sqlite3.DatabaseError)):
        def fails(*a, code=code, kind=kind, **kw):
            raise error(code, kind)

        with monkeypatch.context() as m:
            m.setattr(AuthStore, "attempt", fails)
            m.setattr(AuthStore, "who", fails)  # `session` asks it too
            client = api.new()
            for r in (client.post("/api/login", json={"username": "nobody", "password": "x"}, headers=H),
                      client.get("/api/me"), client.post("/api/logout", headers=H)):
                assert (r.status_code, r.json()) == (503, {"detail": NOT_NOW})


@SQLITE_FILE
def test_a_read_that_fails_names_the_store_and_claims_no_change(api, monkeypatch):
    operator = api.login("operator")

    def full(self):
        raise error(sqlite3.SQLITE_IOERR_READ)

    monkeypatch.setattr(CoreService, "storage_stats", full)
    r = operator.get("/api/storage")
    assert r.status_code == 503 and "cannot use its storage" in r.json()["detail"]
    assert "may have been done" not in r.json()["detail"]


def read_only(monkeypatch, on):
    """Every connection opened from now on is refused its writes by SQLite, or none is."""
    real = SqliteStorage.__init__ if not hasattr(read_only, "real") else read_only.real
    read_only.real = real

    def init(self, *a, **kw):
        real(self, *a, **kw)
        if on:
            self.connection.execute("PRAGMA query_only=ON")

    monkeypatch.setattr(SqliteStorage, "__init__", init)


@SQLITE_FILE
def test_the_dashboard_names_the_servers_storage_and_recovers(api, monkeypatch):
    admin, viewer = api.login("admin"), api.login("viewer")
    read_only(monkeypatch, True)
    for client in (admin, viewer):
        out = client.get("/api/attention").json()
        (first, *_) = out["advisories"]
        assert first["cause"] == "server_storage" and first["severity"] == "error" and first["node"] is None
        assert out["nodes"] == []
    assert "node_storage" not in shown(admin)  # the last report of a node is old by now
    for path in ("/", "/static/app.js", "/api/me", "/api/sensors", "/api/events", "/api/summary",
                 "/api/sensors/timeline", "/api/privacy", "/api/nodes", "/api/storage", "/api/first-run",
                 "/api/history?day=2026-12-22"):
        assert admin.get(path).status_code == 200, path
    metrics = admin.get("/metrics", headers={"authorization": "Bearer tok"}).text
    assert "signalweave_storage_writable 0" in metrics
    assert 'signalweave_advisories{node="server",cause="server_storage"} 1' in metrics
    r = admin.put("/api/retention", json={"short": 3}, headers=H)
    assert r.status_code == 503 and "cannot use its storage" in r.json()["detail"]
    r = api.new().post("/api/login", json={"username": "admin", "password": PW}, headers=H)
    assert r.status_code == 503 and r.json()["detail"] == NOT_NOW and "set-cookie" not in r.headers
    read_only(monkeypatch, False)
    assert "server_storage" not in shown(admin)
    metrics = admin.get("/metrics", headers={"authorization": "Bearer tok"}).text
    assert "signalweave_storage_writable 1" in metrics
    assert api.login("admin")


@SQLITE_FILE
@pytest.mark.parametrize("limit", ["no file may grow", "no file may be written"])
def test_the_dashboard_on_a_disk_that_takes_no_writes(api, tmp_path, limit):
    """The operating system refuses the writes, as on a full disk. No SQLite setting is involved."""
    resource = pytest.importorskip("resource")
    admin = api.login("admin")
    assert "server_storage" not in shown(admin)
    sizes = [p.stat().st_size for p in tmp_path.glob("core.db*") if not p.name.endswith("-shm")]
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (0 if limit == "no file may be written" else min(sizes), hard))
    try:
        out = admin.get("/api/attention")
        again = admin.get("/api/me").status_code, admin.get("/").status_code, admin.get("/api/summary").status_code
        signed_in = api.new().post("/api/login", json={"username": "admin", "password": PW}, headers=H)
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    assert out.status_code == 200 and out.json()["advisories"][0]["cause"] == "server_storage", out.text
    assert again == (200, 200, 200)
    assert signed_in.status_code == 503 and signed_in.json()["detail"] == NOT_NOW
    assert "server_storage" not in shown(admin) and api.login("viewer")


@SQLITE_FILE
def test_a_fault_that_only_core_sees_reaches_the_dashboard(api):
    admin = api.login("admin")
    watch = StorageWatch(api.core, Clock())
    watch.failed(error(sqlite3.SQLITE_CORRUPT, sqlite3.DatabaseError))
    watch.check()
    assert "damaged" in shown(admin)["server_storage"]["text"]


@SQLITE_FILE
def test_a_database_error_that_is_a_bug_stays_a_500(api, monkeypatch):
    admin = api.login("admin")

    def bug(self):
        raise sqlite3.IntegrityError("UNIQUE constraint failed")

    def other(self):
        self.db.execute("SELECT no_such_column FROM events")

    for wrong in (bug, other):
        monkeypatch.setattr(CoreService, "storage_stats", wrong)
        assert admin.get("/api/storage").status_code == 500


def test_low_space_shows_for_operators_and_in_the_metrics(api, monkeypatch):
    operator, viewer = api.login("operator"), api.login("viewer")
    monkeypatch.setattr(type(api.core.storage), "free_bytes", lambda self: 700_000_000)
    assert "700 MB left" in shown(operator)["disk_low"]["text"] and shown(viewer) == {}
    s = operator.get("/api/storage").json()
    assert (s["free_disk_bytes"], s["free_warn_bytes"]) == (700_000_000, 1_024_000_000)
    lines = operator.get("/metrics", headers={"authorization": "Bearer tok"}).text.splitlines()
    assert "signalweave_storage_free_bytes 700000000" in lines and "signalweave_storage_writable 1" in lines
    assert "signalweave_storage_free_warn_bytes 1024000000" in lines
    assert 'signalweave_advisories{node="server",cause="disk_low"} 1' in lines


def test_the_schema_and_the_guide_name_what_is_new():
    from pathlib import Path
    docs = Path(__file__).resolve().parents[1] / "docs"
    guide = (docs / "DEPLOYMENT.md").read_text()
    for word in ("SW_DISK_WARN_MB", "signalweave_storage_free_bytes", "signalweave_storage_writable",
                 "signalweave_database_used_bytes", "signalweave_database_reusable_bytes", "7 days after"):
        assert word in guide, word
    steps = (docs / "PI-OPERATIONS.md").read_text().split("### Disk full", 1)[1].split("\n### ", 1)[0]
    assert "Nobody can sign in" in steps and "a known gap" not in steps
