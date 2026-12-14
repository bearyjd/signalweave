"""Pipelined delivery (ADR-0012): the node over the real MqttTransport with a simulated broker link and a
fake clock. No broker and no sockets are used; only the paho client's publish and connection state are replaced."""
import heapq
import itertools
import json
import random
import socket
import time
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("paho.mqtt.client")

import signalweave_edge.spool as spool_module
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import handle
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge.main import wait_and_flush
from signalweave_edge.transport import MqttTransport
from signalweave_events import make_event
from signalweave_sdk import Capabilities, SensorAdapter

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


class Clock:
    """Stands in for the `time` module of the spool and for the transport's clock."""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    monotonic = time


class Info:
    def __init__(self, mid):
        self.mid, self.rc = mid, 0


class Link:
    """A broker and a core behind a link with a delay. `fate` decides what happens to each publish:
    a list of (delay, what) with what in "deliver" (core stores and answers), "puback" and "ack"."""

    def __init__(self, monkeypatch, *, rtt=0.6, window=16, fate=None):
        self.clock, self.core = Clock(), CoreService()
        self.core.db.execute("PRAGMA synchronous=OFF")
        self.rtt, self.fate = rtt, fate or (lambda: [(rtt / 2, "deliver"), (rtt, "puback")])
        monkeypatch.setattr(spool_module, "time", self.clock)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.t = MqttTransport("127.0.0.1", port, client_id="n", window=window)
        self.t._c.loop_stop()
        self.t._clock = self.clock.time
        monkeypatch.setattr(self.t._c, "is_connected", lambda: True)
        monkeypatch.setattr(self.t._c, "publish", self._publish)
        self.queue, self.order, self.mids, self.handed = [], itertools.count(), itertools.count(1), []

    def _publish(self, topic, payload, qos=0):
        mid = next(self.mids)
        self.handed.append(json.loads(payload)["event_id"])
        for delay, what in self.fate():
            heapq.heappush(self.queue, (self.clock.now + delay, next(self.order), what, mid, topic, payload))
        return Info(mid)

    def advance(self, to):
        while self.queue and self.queue[0][0] <= to:
            at, _, what, mid, topic, payload = heapq.heappop(self.queue)
            self.clock.now = at
            if what == "puback":
                self.t._on_publish(None, None, mid, 0, None)
            elif what == "ack":
                self.t._acks.append(json.loads(payload)["event_id"])
            else:
                ack = handle(self.core, topic, payload, T0 + timedelta(hours=1))
                event_id = json.loads(ack[1])["event_id"]
                for delay, back in self.answer():
                    heapq.heappush(self.queue, (at + delay, next(self.order), back, mid, topic,
                                                json.dumps({"event_id": event_id}).encode()))
        self.clock.now = to

    def answer(self):
        return [(self.rtt / 2, "ack")]


def event(i):
    return make_event(sensor_id="s", node_id="n", event_type="weather.observation", when=T0, adapter="t",
                      event_id=f"event-{i:06d}", metadata={"temp_c": 1})


def node(transport, adapters=(), **kw):
    n = EdgeNode("n", list(adapters), PrivacyFilter(PrivacyPolicy(), "n"), Spool(), transport,
                 require_ack=True, **kw)
    n.start()
    return n


def fill(n, count):
    for i in range(count):
        n.spool.enqueue(event(i))


def row(n, i):
    return n.spool.db.execute("SELECT sent, published_at FROM spool WHERE event_id=?",
                              (f"event-{i:06d}",)).fetchone()


def test_a_flush_never_waits_and_hands_over_one_window(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])  # no PUBACK, ever
    n = node(link.t)
    fill(n, 1000)
    began = time.perf_counter()
    assert n.flush() == 16
    assert time.perf_counter() - began < 0.05
    assert n.flush() == 0 and len(link.handed) == 16
    assert n.status()["in_flight"] == 16 and n.status()["publish_window"] == 16
    assert n.status()["stalled"] == 0 and n.status()["publish_refused"] == 0
    assert n.status()["instance"] == 0 and n.status()["session_takeovers"] == 0


def test_in_flight_rows_are_not_resent_and_the_retry_timer_starts_at_the_puback(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])
    n = node(link.t, retry_after=30)
    fill(n, 3)
    assert n.flush() == 3
    link.clock.now += 1
    assert n.flush() == 0 and len(link.handed) == 3
    assert row(n, 0) == (0, None)  # handed over is not published
    link.t._on_publish(None, None, 1, 0, None)
    n.flush()
    assert row(n, 0) == (0, link.clock.now) and row(n, 1) == (0, None) and len(link.handed) == 3
    link.clock.now += 31  # row 0 is due again; 1 and 2 are still with the client
    link.t._on_publish(None, None, 2, 0, None)
    link.t._on_publish(None, None, 3, 0, None)
    assert n.flush() == 1 and link.handed[3:] == ["event-000000"]


def test_a_row_core_confirms_before_its_puback_is_finished_and_never_resent(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])
    n = node(link.t, retry_after=0)
    fill(n, 1)
    n.flush()
    link.t._acks.append("event-000000")
    assert n.flush() == 0 and row(n, 0)[0] == 1 and n.spool.backlog() == 0
    link.t._on_publish(None, None, 1, 0, None)
    n.flush()
    link.clock.now += 120
    assert n.flush() == 0 and len(link.handed) == 1


def test_nothing_new_is_sent_while_the_oldest_publish_is_stalled(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])
    n = node(link.t)
    fill(n, 2)
    n.flush()
    n.spool.enqueue(event(2))
    link.clock.now += 2.1
    assert n.flush() == 0 and len(link.handed) == 2
    link.t._on_publish(None, None, 1, 0, None)
    link.t._on_publish(None, None, 2, 0, None)
    assert n.flush() == 1 and link.handed[-1] == "event-000002"


def test_a_stale_publish_is_offered_again_with_a_smaller_window(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])
    n = node(link.t)
    fill(n, 1)
    n.flush()
    link.clock.now += 89
    assert n.flush() == 0 and n.status()["stalled"] == 0
    link.clock.now += 2
    assert n.flush() == 1 and link.handed == ["event-000000"] * 2
    assert n.status()["stalled"] == 1 and n.status()["publish_window"] == 8
    link.t._on_publish(None, None, 2, 0, None)
    n.flush()
    assert n.status()["publish_window"] == 9


def test_stopping_records_what_was_acknowledged_and_hands_over_nothing_more(monkeypatch):
    link = Link(monkeypatch, fate=lambda: [])
    n = node(link.t)
    fill(n, 40)
    assert n.flush() == 16
    link.t._on_publish(None, None, 1, 0, None)
    link.t._acks.append("event-000001")
    n.stop(T0)
    assert row(n, 0) == (0, link.clock.now) and row(n, 1)[0] == 1
    assert len(link.handed) == 16


class EverySecond(SensorAdapter):
    adapter_name = "t"

    def capabilities(self):
        return Capabilities((), 1.0)

    def poll(self, now):
        return [make_event(sensor_id=self.sensor_id, node_id="n", event_type="weather.observation", when=now,
                           adapter="t", metadata={"temp_c": 1})]


def test_four_sensors_keep_up_over_a_600_ms_round_trip_without_slow_ticks(monkeypatch):
    link = Link(monkeypatch, rtt=0.6)
    n = node(link.t, [EverySecond(f"n-{i}", "n") for i in range(4)], heartbeat_s=0)
    start, peak, slowest = link.clock.now, 0, 0.0
    for step in range(1200):  # 120 s in steps of 0.1 s, a tick every tenth one
        link.advance(start + step / 10)
        if step % 10:
            n.flush()
        else:
            began = time.perf_counter()
            n.tick(T0 + timedelta(seconds=step // 10))
            slowest = max(slowest, time.perf_counter() - began)
        peak = max(peak, n.spool.backlog())
    stored = len(link.core.events("weather.observation"))
    assert stored / 120 >= 3.8 and peak < 20, (stored, peak)
    assert slowest < 0.05, slowest
    assert n.status()["stalled"] == 0


def test_loss_duplication_and_reordering_end_with_every_event_stored_once(monkeypatch):
    rng = random.Random(12)

    def late():
        return rng.uniform(0.1, 1.5)

    def copies(what):
        chance = rng.random()
        return [] if chance < 0.02 else [(late(), what) for _ in range(2 if chance > 0.9 else 1)]

    link = Link(monkeypatch, fate=lambda: copies("deliver") + copies("puback"))
    link.answer = lambda: copies("ack")
    n = node(link.t, retry_after=30)
    fill(n, 2000)
    start = link.clock.now
    for step in range(1, 100_000):
        link.advance(start + step / 2)
        n.flush()
        if not step % 100 and not n.spool.backlog():
            break
    assert n.spool.backlog() == 0
    assert len(link.handed) > 2000  # something was lost and sent again
    assert n.status()["stalled"] > 0
    ids = [e["event_id"] for e in link.core.events(limit=10_000)]
    assert sorted(ids) == [f"event-{i:06d}" for i in range(2000)]


class Unconfirming(MemoryTransport):
    confirms_delivery = False


def test_a_transport_that_does_not_confirm_delivery_requires_acknowledgement_mode(monkeypatch):
    for transport in (Unconfirming(), Link(monkeypatch).t):
        with pytest.raises(ValueError, match="require_ack"):
            EdgeNode("n", [], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), transport)


class Counting:
    def __init__(self, stop=None):
        self.flushes, self.stop = 0, stop

    def flush(self):
        self.flushes += 1
        if self.stop is not None and self.flushes == 2:
            self.stop.append(1)


def test_the_main_loop_flushes_between_ticks_and_stops_promptly():
    steady = Counting()
    wait_and_flush(steady, 0.35, [])
    assert 2 <= steady.flushes <= 4
    stop = []
    stopping = Counting(stop)
    began = time.monotonic()
    wait_and_flush(stopping, 30, stop)
    assert stopping.flushes == 2 and time.monotonic() - began < 1
