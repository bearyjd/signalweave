"""What has to go out again, and what must not stand in the way of newer events."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
import signalweave_edge.spool as spool_module
from signalweave_adapter_env.presence import Enrollments, PresenceAdapter
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import handle
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_events import make_event

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
MINE = "02:11:22:33:44:55"


class Clock:
    """Stands in for the `time` module of the spool."""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    monotonic = time


def event(i, when=T0):
    return make_event(sensor_id="s", node_id="n", event_type="weather.observation", when=when, adapter="t",
                      event_id=f"event-{i:06d}", metadata={"temp_c": 1})


def wired(core, node, now):
    """The node's transport, with core at the other end of it."""
    def deliver(topic, payload):
        if ack := handle(core, topic, payload, now()):
            node.transport.acks.append(json.loads(ack[1])["event_id"])

    node.transport.subscribers = [deliver]
    return node


def make_node(spool, adapters=()):
    n = EdgeNode("n", list(adapters), PrivacyFilter(PrivacyPolicy(), "n"), spool, MemoryTransport(),
                 require_ack=True)
    n.start()
    return n


def ids(rows):
    return [json.loads(payload)["event_id"] for _, payload in rows]


@pytest.mark.sqlite_only  # restores a copy made with SQLite's own backup call
def test_a_withdrawal_that_core_had_confirmed_is_sent_again_after_a_restart(tmp_path):
    table, enrolled = tmp_path / "arp", str(tmp_path / "e.json")
    table.write_text(f"192.168.1.9 dev eth0 lladdr {MINE}  ref 1 used 5/1/5probes 1 REACHABLE \n")

    def start():
        adapter = PresenceAdapter("pres", "n", {"enrollments": enrolled, "table": str(table)}, nudge=lambda _ip: None)
        return make_node(Spool(str(tmp_path / "spool.db")), [adapter])

    def present(core):
        return [e["metadata"]["present"] for e in core.events("presence.enrolled_device")
                if not e["metadata"].get("withdrawn")]

    Enrollments(enrolled).add("alex", MINE, "Alex, 2026-01-01")
    core = CoreService(str(tmp_path / "core.db"))
    node = wired(core, start(), lambda: T0)
    node.tick(T0)
    node.flush()
    assert present(core) == [True]
    with sqlite3.connect(tmp_path / "backup.db") as copy:
        core.db.backup(copy)
    Enrollments(enrolled).remove("alex")
    later = T0 + timedelta(minutes=1)
    node = wired(core, start(), lambda: later)
    node.tick(later)
    node.flush()
    assert present(core) == [] and node.spool.backlog() == 0  # erased, confirmed: the notice is a finished row

    restored = CoreService(str(tmp_path / "backup.db"))
    assert present(restored) == [True]
    again = T0 + timedelta(minutes=2)
    node = wired(restored, start(), lambda: again)
    node.tick(again)
    node.flush()
    assert present(restored) == [] and node.spool.backlog() == 0


def test_a_repeated_command_answer_goes_out_again(tmp_path):
    node = make_node(Spool(str(tmp_path / "spool.db")))
    node.spool.enqueue(node._command_result(T0, 3, "applied", None))
    node.flush()
    node.transport.acks.append(json.loads(node.transport.log[-1][1])["event_id"])
    node.flush()
    assert node.spool.backlog() == 0
    later = T0 + timedelta(seconds=60)
    node.transport.log.clear()

    class Asked:
        key = None

        class state:
            last_seq, last_result, last_reason, unreadable = 3, "applied", None, False

    node.remote = Asked()
    import signalweave_edge.node as node_module
    real = node_module.open_command
    node_module.open_command = lambda *_: ({"seq": 3}, None)
    try:
        node.transport.commands.append(b"again")
        node.tick(later)
    finally:
        node_module.open_command = real
    answers = [d for _, p in node.transport.log if (d := json.loads(p))["event_type"] == "node.command"]
    assert [(d["timestamp"], d["metadata"]["seq"]) for d in answers] == [("2026-01-05T00:01:00Z", 3)]


def test_an_answer_repeated_while_the_file_takes_no_writes_is_not_lost(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(spool_module, "time", clock)
    spool = Spool(str(tmp_path / "spool.db"))
    spool.enqueue(event(1))
    spool.confirm(["event-000001"])
    spool.db.execute("PRAGMA query_only=ON")
    spool.enqueue(event(1), again=True)
    assert spool.held == 1 and ids(spool.pending()) == ["event-000001"]
    spool.db.execute("PRAGMA query_only=OFF")
    clock.now += spool.RETRY_S
    spool.enqueue(event(2))
    assert spool.held == 0 and ids(spool.pending()) == ["event-000001", "event-000002"]
    assert spool.db.execute("SELECT COUNT(*) FROM spool").fetchone() == (spool._rows,)


def test_a_finished_event_stays_finished_without_being_asked_for_again():
    spool = Spool()
    spool.enqueue(event(1))
    spool.confirm(["event-000001"])
    spool.enqueue(event(1))
    assert spool.pending() == [] and spool.backlog() == 0
    spool.enqueue(event(1), again=True)
    spool.enqueue(event(1), again=True)  # one that still waits is left as it is
    assert spool.backlog() == 1 and spool._rows == 1


def test_never_published_rows_go_first_then_those_tried_longest_ago(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(spool_module, "time", clock)
    spool = Spool()
    for i in range(3):
        spool.enqueue(event(i))
    first = spool.pending()
    spool.mark_published(first[1][0])
    clock.now += 1
    spool.mark_published(first[0][0])
    clock.now += 60
    spool.enqueue(event(3))
    order = [f"event-{i:06d}" for i in (2, 3, 1, 0)]
    assert ids(spool.pending(retry_after=30)) == order
    assert ids(spool.pending(limit=2, retry_after=30)) == order[:2]
    spool.db.execute("PRAGMA query_only=ON")  # the same while what is published is remembered in memory only
    spool.mark_published(first[2][0])
    spool.enqueue(event(4))
    clock.now += 60
    assert spool.fault and ids(spool.pending(retry_after=30)) == [f"event-{i:06d}" for i in (3, 4, 1, 0, 2)]
    assert ids(spool.pending(limit=2, retry_after=30)) == ["event-000003", "event-000004"]


def test_the_rows_to_send_are_found_without_sorting_the_backlog():
    spool, asked = Spool(), []
    spool.enqueue(event(1))
    spool.db.set_trace_callback(asked.append)
    spool.pending(limit=16, retry_after=30)
    spool.db.set_trace_callback(None)
    for query in asked:
        plan = " ".join(r[-1] for r in spool.db.execute(f"EXPLAIN QUERY PLAN {query}"))
        assert "ix_spool_due" in plan and "TEMP B-TREE" not in plan


def test_events_stamped_ahead_do_not_stop_newer_ones(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(spool_module, "time", clock)
    core = CoreService(node_rate=5, node_burst=20)
    node = make_node(Spool(str(tmp_path / "spool.db")))

    def now():
        return T0 + timedelta(seconds=clock.now - 1_000_000.0)

    wired(core, node, now)
    for i in range(600):
        node.spool.enqueue(event(i, when=T0 + timedelta(days=2)))

    def run(seconds):  # one event each 0.1 s: a pass over the backlog takes longer than `retry_after`
        for _ in range(seconds * 10):
            clock.now += 0.1
            for seq, payload in node.spool.pending(limit=1, retry_after=30):
                node.transport.publish(node.topic, payload.encode(), token=seq)
                node.spool.mark_published(seq)
            node.spool.confirm(node.transport.drain_acks())

    run(100)
    for i in range(600, 605):
        node.spool.enqueue(event(i, when=now()))
    run(5)
    assert len(core.events("weather.observation")) == 5 and node.spool.backlog() == 600


def test_an_event_stamped_ahead_costs_no_rate_token():
    core = CoreService(node_rate=1, node_burst=2)

    def send(i, when):
        return core.ingest(json.dumps(event(i, when).to_dict()), T0, source_node="n")

    assert [send(i, T0 + timedelta(days=2)) for i in range(5)] == ["deferred"] * 5
    assert [send(i, T0) for i in range(5, 8)] == ["accepted", "accepted", "deferred"]
    assert send(8, T0 + timedelta(days=2)) == "deferred"  # an empty bucket stays empty
    assert [k for _, k, _ in core.audit_log()] == ["defer.future_timestamp", "defer.rate_limit"]
