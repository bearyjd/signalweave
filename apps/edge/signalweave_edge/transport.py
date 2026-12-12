from __future__ import annotations

import abc
import json
from collections import deque
from typing import Callable


class Transport(abc.ABC):
    @abc.abstractmethod
    def publish(self, topic: str, payload: bytes) -> None:
        """Deliver payload or raise. Must not silently drop."""

    def drain_acks(self) -> list[str]:
        """Event ids core has confirmed since the last call (empty if acks are not used)."""
        return []

    def drain_commands(self) -> list[bytes]:
        """Raw settings commands received since the last call (empty if this node takes none)."""
        return []


class MemoryTransport(Transport):
    """In-process transport for tests/simulation; `up=False` simulates a network outage."""

    def __init__(self) -> None:
        self.up = True
        self.subscribers: list[Callable[[str, bytes], None]] = []
        self.log: list[tuple[str, bytes]] = []
        self.acks: list[str] = []
        self.commands: list[bytes] = []

    def drain_commands(self) -> list[bytes]:
        out, self.commands = self.commands, []
        return out

    def drain_acks(self) -> list[str]:
        out, self.acks = self.acks, []
        return out

    def publish(self, topic: str, payload: bytes) -> None:
        if not self.up:
            raise ConnectionError("simulated network outage")
        self.log.append((topic, payload))
        for sub in self.subscribers:
            sub(topic, payload)


class MqttTransport(Transport):
    """MQTT v5 publisher (QoS 1). Connects in the background, so an unreachable broker never
    blocks the node; publish() raises until connected and the spool retries.

    A dead link is only noticed when the keepalive expires. Until then publish() waits once for
    an acknowledgement, then fails immediately while that message is outstanding, so sensor
    polling is not slowed by the outage."""

    def __init__(self, host: str, port: int = 8883, *, client_id: str, username: str | None = None,
                 password: str | None = None, cafile: str | None = None,
                 ack_topic: str | None = None, command_topic: str | None = None) -> None:
        import paho.mqtt.client as mqtt  # optional dependency (extra: mqtt)

        self._c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                              protocol=mqtt.MQTTv5)
        if username:
            self._c.username_pw_set(username, password)
        if cafile:
            self._c.tls_set(ca_certs=cafile)
        self._unacked = None
        self._ack_topic = ack_topic
        self._command_topic = command_topic
        self._commands: deque[bytes] = deque(maxlen=8)  # core sends again until it is answered
        self._acks: deque[str] = deque()  # appended by the network thread, drained by the node
        self._c.on_message = self._on_message
        self._c.on_connect = self._on_connect
        self._c.reconnect_delay_set(min_delay=1, max_delay=5)  # LAN broker: retry often
        self._c.connect_async(host, port, keepalive=15)
        self._c.loop_start()

    def _on_connect(self, *_a) -> None:
        self._unacked = None  # a new connection gets a fresh attempt
        if self._ack_topic:
            self._c.subscribe(self._ack_topic, qos=1)
        if self._command_topic:
            self._c.subscribe(self._command_topic, qos=1)

    def drain_commands(self) -> list[bytes]:
        return [self._commands.popleft() for _ in range(len(self._commands))]

    def _on_message(self, _c, _u, msg) -> None:
        if self._command_topic and msg.topic == self._command_topic:
            self._commands.append(bytes(msg.payload))
            return
        try:
            event_id = json.loads(msg.payload)["event_id"]
        except (ValueError, KeyError, TypeError):
            return
        if isinstance(event_id, str):
            self._acks.append(event_id)

    def drain_acks(self) -> list[str]:
        return [self._acks.popleft() for _ in range(len(self._acks))]

    def publish(self, topic: str, payload: bytes) -> None:
        # Refuse while offline: paho would queue the message itself and every spool retry would
        # add another copy to that in-memory queue.
        if not self._c.is_connected():
            raise ConnectionError("MQTT not connected")
        if self._unacked is not None and not self._unacked.is_published():
            raise ConnectionError("MQTT still waiting for an earlier acknowledgement")
        self._unacked = None
        info = self._c.publish(topic, payload, qos=1)
        info.wait_for_publish(timeout=5)
        if not info.is_published():
            self._unacked = info
            raise ConnectionError("MQTT publish not acknowledged")
