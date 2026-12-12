import socket

import pytest

pytest.importorskip("paho.mqtt.client")

from signalweave_edge.transport import MqttTransport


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


class _NeverAcked:
    def wait_for_publish(self, timeout=None):
        pass

    def is_published(self):
        return False


def test_dead_link_costs_one_wait_not_one_per_attempt(monkeypatch):
    t = MqttTransport("127.0.0.1", _closed_port(), client_id="test")
    sent = []
    try:
        monkeypatch.setattr(t._c, "is_connected", lambda: True)  # link died, not yet noticed
        monkeypatch.setattr(t._c, "publish", lambda *a, **k: sent.append(a) or _NeverAcked())
        for _ in range(3):
            with pytest.raises(ConnectionError):
                t.publish("t", b"{}")
        assert len(sent) == 1
        t._on_connect()  # reconnected: try again
        with pytest.raises(ConnectionError):
            t.publish("t", b"{}")
        assert len(sent) == 2
    finally:
        t._c.loop_stop()
