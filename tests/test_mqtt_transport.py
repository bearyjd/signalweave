import itertools
import socket
import threading
import time

import pytest

mqtt = pytest.importorskip("paho.mqtt.client")

from signalweave_edge.transport import Backpressure, MqttTransport


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_unreachable_broker_neither_blocks_startup_nor_queues_in_the_client():
    t = MqttTransport("127.0.0.1", _closed_port(), client_id="test")  # must return, not raise
    try:
        for _ in range(3):
            with pytest.raises(ConnectionError):
                t.publish("signalweave/v1/test/events", b"{}")
        assert not t._c._out_messages  # spool is the only buffer
    finally:
        t._c.loop_stop()


class _Info:
    def __init__(self, mid, rc=0):
        self.mid, self.rc = mid, rc


class _Link:
    """The paho client of a connected transport, with its publish() replaced: the test decides what comes back."""

    def __init__(self, monkeypatch, **kw):
        self.t = MqttTransport("127.0.0.1", _closed_port(), client_id="test", **kw)
        self.t._c.loop_stop()
        self.now, self.connected, self.rc, self.sent = 1000.0, True, 0, []
        self.t._clock = lambda: self.now
        monkeypatch.setattr(self.t._c, "is_connected", lambda: self.connected)
        monkeypatch.setattr(self.t._c, "publish", self.publish)

    def publish(self, topic, payload, qos=0):
        self.sent.append(payload)
        return _Info(len(self.sent), self.rc)

    def puback(self, mid, code=0):
        self.t._on_publish(None, None, mid, code, None)

    def offer(self, n):
        """Try to publish n events; returns the tokens that were taken."""
        taken = []
        for token in range(n):
            try:
                self.t.publish("t", b"{}", token=token)
                taken.append(token)
            except ConnectionError:
                pass
        return taken


def test_dead_link_costs_no_wait_and_at_most_one_window(monkeypatch):
    link = _Link(monkeypatch, window=16)  # link died, not yet noticed
    began = time.perf_counter()
    assert len(link.offer(100)) == 16
    assert time.perf_counter() - began < 0.2
    assert len(link.sent) == 16
    link.now += 3  # past the stall time
    assert link.offer(5) == [] and len(link.sent) == 16
    link.t._on_connect()  # reconnected: paho sends the same sixteen again, so no place is free
    assert link.offer(5) == [] and len(link.sent) == 16
    for mid in (1, 2, 3):
        link.puback(mid)
    assert len(link.offer(10)) == 3 and len(link.sent) == 19


def test_the_stall_guard_blocks_even_when_the_window_has_room(monkeypatch):
    link = _Link(monkeypatch)
    link.offer(2)
    link.now += 1.9
    assert link.t.window_free() == 14
    link.now += 0.2
    with pytest.raises(Backpressure):
        link.t.publish("t", b"{}")
    assert len(link.sent) == 2
    link.puback(1)
    link.puback(2)
    assert link.t.window_free() == 16


def test_publish_is_mapped_by_mid_and_unknown_or_repeated_mids_are_ignored(monkeypatch):
    link = _Link(monkeypatch, window=3)
    for token in (10, 11, 12):
        link.t.publish("t", b"{}", token=token)
    with pytest.raises(Backpressure):
        link.t.publish("t", b"{}", token=13)
    assert link.t.in_flight() == {10, 11, 12}
    link.puback(99)  # not ours
    link.puback(2)
    link.puback(2)
    assert link.t.window_free() == 1
    assert link.t.in_flight() == {10, 11, 12}  # 11 is acknowledged but not reported yet: not to be sent again
    assert link.t.drain_published() == [11]
    assert link.t.drain_published() == [] and link.t.in_flight() == {10, 12}


def test_a_puback_that_arrives_before_publish_returns_is_matched(monkeypatch):
    link = _Link(monkeypatch, window=1)

    def acked_at_once(topic, payload, qos=0):
        link.puback(7)
        return _Info(7)

    monkeypatch.setattr(link.t._c, "publish", acked_at_once)
    link.t.publish("t", b"{}", token=5)
    assert link.t.drain_published() == [5] and link.t.window_free() == 1 and link.t.in_flight() == set()


def test_queue_full_is_backpressure_and_no_connection_still_counts_as_stored(monkeypatch):
    link = _Link(monkeypatch)
    link.rc = mqtt.MQTT_ERR_QUEUE_SIZE
    with pytest.raises(Backpressure):
        link.t.publish("t", b"{}", token=1)
    assert link.t.in_flight() == set() and link.t.window_free() == 16
    link.rc = mqtt.MQTT_ERR_NO_CONN  # the link went away inside publish: paho has stored the message
    link.t.publish("t", b"{}", token=2)
    assert link.t.in_flight() == {2} and link.t.window_free() == 15


def test_a_refusing_puback_frees_the_place_and_is_counted(monkeypatch):
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.reasoncodes import ReasonCode

    link = _Link(monkeypatch, window=1)
    link.t.publish("t", b"{}", token=4)
    link.puback(1, ReasonCode(PacketTypes.PUBACK, "Not authorized"))
    assert link.t.drain_published() == [4] and link.t.publish_refused == 1 and link.t.window_free() == 1
    link.t.publish("t", b"{}", token=5)
    link.puback(2, ReasonCode(PacketTypes.PUBACK, "No matching subscribers"))  # 0x10 is a success
    assert link.t.drain_published() == [5] and link.t.publish_refused == 1


def test_stale_entries_halve_the_window_and_successful_pubacks_grow_it(monkeypatch):
    link = _Link(monkeypatch, window=16)
    link.offer(16)
    link.now += 91
    assert link.t.drain_published() == []
    assert link.t.stalled == 16 and link.t.publish_window == 8 and link.t.in_flight() == set()
    assert len(link.offer(20)) == 8
    link.puback(1)  # given up on: a late PUBACK for it changes nothing
    link.t.drain_published()
    assert link.t.publish_window == 8
    for mid in range(17, 25):
        link.puback(mid)
    link.t.drain_published()
    assert link.t.publish_window == 16
    for _ in range(20):
        assert link.offer(1) == [0]
        link.puback(len(link.sent))
        link.t.drain_published()
    assert link.t.publish_window == 16  # never past the configured window
    for _ in range(6):
        link.offer(16)
        link.now += 91
        link.t.drain_published()
    assert link.t.publish_window == 1  # never below 1


def test_one_stall_halves_the_window_once_although_entries_expire_in_many_flushes(monkeypatch):
    link = _Link(monkeypatch, window=16)
    for _ in range(16):  # sent 0.1 s apart, so they go stale one flush after another
        assert link.offer(1) == [0]
        link.now += 0.1
    link.now += 88
    for _ in range(40):
        link.now += 0.1
        link.t.drain_published()
    assert link.t.stalled == 16 and link.t.publish_window == 8


def test_a_link_slower_than_the_stall_time_still_widens_the_window_again(monkeypatch):
    link = _Link(monkeypatch, window=16)
    link.offer(16)
    link.now += 91
    link.t.drain_published()
    assert link.t.publish_window == 8
    for _ in range(3):
        first = len(link.sent) + 1
        link.offer(16)
        link.now += 3  # every round trip is above stall_s
        for mid in range(first, len(link.sent) + 1):
            link.puback(mid)
        link.t.drain_published()
    assert link.t.publish_window == 16


def test_a_refusing_puback_does_not_widen_the_window(monkeypatch):
    link = _Link(monkeypatch, window=16)
    link.offer(16)
    link.now += 91
    link.t.drain_published()
    link.offer(1)
    link.puback(17, 0x87)
    link.t.drain_published()
    assert link.t.publish_window == 8 and link.t.publish_refused == 1


def test_the_stall_and_stale_clocks_stop_while_disconnected_and_restart_on_reconnect(monkeypatch):
    link = _Link(monkeypatch, window=4)
    link.offer(2)
    link.connected = False
    link.t._on_disconnect()
    link.now += 500
    assert link.t.drain_published() == [] and link.t.stalled == 0 and link.t.window_free() == 2
    link.connected = True  # paho reports the connection before it calls on_connect
    assert link.t.drain_published() == [] and link.t.stalled == 0
    link.t._on_connect()
    assert link.t.drain_published() == [] and link.t.stalled == 0
    assert link.t.window_free() == 2  # no stall, and no place freed by reconnecting
    link.now += 91
    link.t.drain_published()
    assert link.t.stalled == 2


@pytest.mark.parametrize("reason,takeovers", [("Session taken over", 1), ("Server shutting down", 0)])
def test_one_disconnect_handler_counts_a_takeover_and_records_the_link_as_down(monkeypatch, reason, takeovers):
    from paho.mqtt.packettypes import PacketTypes
    from paho.mqtt.reasoncodes import ReasonCode

    code = ReasonCode(PacketTypes.DISCONNECT, reason)
    assert (code.value == 142) is bool(takeovers)
    link = _Link(monkeypatch)
    link.offer(2)
    link.t._c.on_disconnect(link.t._c, None, None, code, None)  # as paho calls it
    assert link.t.session_takeovers == takeovers
    link.now += 500  # still "connected" here: only the recorded disconnect can stop the clocks
    assert link.t.drain_published() == [] and link.t.stalled == 0 and link.t.window_free() == 14


def test_the_window_is_clamped_and_the_client_queue_follows_the_configured_size(monkeypatch):
    for asked, used in ((0, 1), (1, 1), (16, 16), (500, 20)):
        link = _Link(monkeypatch, window=asked)
        assert link.t.publish_window == used and link.t._c.max_queued_messages == 2 * used
    link = _Link(monkeypatch, window=4)
    link.offer(4)
    link.now += 91
    link.t.drain_published()
    assert link.t.publish_window == 2 and link.t._c.max_queued_messages == 8


def test_no_deadlock_when_the_client_calls_back_under_the_mutex_publish_takes(monkeypatch):
    """paho holds its outgoing-message mutex while it calls on_publish and takes the same one inside publish()."""
    link = _Link(monkeypatch, window=20)
    mutex, unacked, mids, stop = threading.Lock(), [], itertools.count(1), threading.Event()

    def publish(topic, payload, qos=0):
        with mutex:
            time.sleep(0.0005)  # let the network thread queue up on the mutex
            mid = next(mids)
            unacked.append(mid)
        return _Info(mid)

    def network():
        while not stop.is_set():
            with mutex:
                while unacked:
                    link.puback(unacked.pop())
                link.t._on_connect()
            time.sleep(0.0001)

    def node():
        done = 0
        while done < 300:
            link.t.drain_published()
            if link.t.window_free():
                link.t.publish("t", b"{}", token=done)
                done += 1
        stop.set()

    monkeypatch.setattr(link.t._c, "publish", publish)
    monkeypatch.setattr(link.t._c, "subscribe", lambda *a, **k: None)
    threads = [threading.Thread(target=f, daemon=True) for f in (network, node)]
    for thread in threads:
        thread.start()
    threads[1].join(timeout=20)
    finished = not threads[1].is_alive()
    stop.set()
    assert finished, "deadlock between publish() and on_publish"
    threads[0].join(timeout=5)
    assert not threads[0].is_alive()


def test_paho_itself_accepts_and_acknowledges_through_the_transport_callbacks(monkeypatch):
    """The real client, no broker: publish() stores the message, its own PUBACK handling calls on_publish."""
    t = MqttTransport("127.0.0.1", _closed_port(), client_id="test", window=2)
    t._c.loop_stop()
    monkeypatch.setattr(t._c, "is_connected", lambda: True)
    t.publish("t", b"{}", token=1)  # there is no socket: MQTT_ERR_NO_CONN, but stored
    [mid] = t._c._out_messages
    with t._c._out_message_mutex:
        t._c._do_on_publish(mid, 0, None)
    assert t.drain_published() == [1] and not t._c._out_messages


@pytest.mark.parametrize("payload, expected", [
    (b'{"event_id": "e1", "outcome": "rejected"}', [("e1", "rejected")]),
    (b'{"event_id": "e1"}', [("e1", None)]),  # a core that does not say
    (b'{"event_id": "e1", "outcome": ["x"]}', [("e1", None)]),
    (b'{"event_id": 1, "outcome": "accepted"}', []), (b'["e1"]', []), (b'not json', [])])
def test_an_answer_from_core_carries_its_outcome(monkeypatch, payload, expected):
    link = _Link(monkeypatch, ack_topic="acks")
    link.t._on_message(None, None, type("Msg", (), {"topic": "acks", "payload": payload})())
    assert link.t.drain_acks() == expected and link.t.drain_acks() == []
