from __future__ import annotations

import abc
import json
import logging
import socket
import ssl
import threading
import time
from collections import deque
from typing import Callable

log = logging.getLogger("signalweave.edge.transport")


SESSION_TAKEN_OVER = 142  # MQTT v5 reason code
TAKEOVERS, TAKEOVER_WINDOW_S = 3, 300.0
TAKEN_OVER_PROBLEM = ("another client is using this node's account (a second edge with this node id, "
                      "or a stolen password)")


def diagnose(host: str, port: int, cafile: str | None, timeout: float = 4.0) -> str:
    """Why can this node not reach its broker? One short label, found by trying the steps in order: the name,
    the TCP connection, the TLS handshake with the node's own CA. It talks only to the configured broker, sends no
    MQTT and no credentials, and the label never contains a secret."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return f"cannot resolve the broker name {host!r}"
    try:
        sock = socket.create_connection(infos[0][4][:2], timeout=timeout)
    except ConnectionRefusedError:
        return f"connection refused at {host}:{port} (is the broker running, and is this the right port?)"
    except TimeoutError:
        return f"no answer from {host}:{port} (timed out: firewall, wrong address or the broker is down)"
    except OSError as exc:
        return f"cannot reach {host}:{port} ({exc.strerror or type(exc).__name__})"
    with sock:
        if not cafile:
            return f"the TCP connection to {host}:{port} works; the broker closed the MQTT session (check the login)"
        try:
            ctx = ssl.create_default_context(cafile=cafile)
        except (OSError, ssl.SSLError):
            return f"the CA file {cafile!r} cannot be read or is not a certificate"
        try:
            with ctx.wrap_socket(sock, server_hostname=host):
                pass
        except ssl.SSLCertVerificationError as exc:
            return f"the broker's TLS certificate is not accepted: {exc.verify_message}"
        except (ssl.SSLError, OSError) as exc:
            return f"the TLS handshake failed ({getattr(exc, 'reason', None) or type(exc).__name__})"
    return f"TLS to {host}:{port} works; the broker closed the MQTT session (check the login and the ACL)"


class Transport(abc.ABC):
    session_takeovers = 0  # times the broker gave this node's session to another client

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
        self._c.on_connect_fail = self._on_connect_fail
        self._c.on_disconnect = self._on_disconnect
        self._where = (host, port, cafile)
        self._problem: str | None = None  # the latest reason the broker could not be reached, None when it can
        self._takeovers: deque[float] = deque(maxlen=TAKEOVERS)  # when the latest ones happened
        self._takeover_said = False
        self._diagnosing = threading.Event()
        self._last_diagnosis = 0.0
        self._c.reconnect_delay_set(min_delay=1, max_delay=5)  # LAN broker: retry often
        self._c.connect_async(host, port, keepalive=15)
        self._c.loop_start()

    def _taken_over(self) -> bool:
        times = self._takeovers
        return len(times) == TAKEOVERS and time.monotonic() - times[0] <= TAKEOVER_WINDOW_S

    @property
    def problem(self) -> str | None:
        """Why the broker cannot be used, or None. A takeover fight outlasts each reconnect, so it is
        not cleared by one."""
        return TAKEN_OVER_PROBLEM if self._taken_over() else self._problem

    def _on_disconnect(self, _c=None, _u=None, _f=None, reason=None, *_a) -> None:
        if getattr(reason, "value", reason) != SESSION_TAKEN_OVER:
            return
        if not self._taken_over():
            self._takeover_said = False  # a new episode
        self.session_takeovers += 1
        self._takeovers.append(time.monotonic())
        if self._taken_over() and not self._takeover_said:
            self._takeover_said = True
            log.warning("cannot use the broker: %s", TAKEN_OVER_PROBLEM)

    def _report(self, problem: str | None) -> None:
        if problem != self._problem:  # say it when it changes, not on every retry
            if problem:
                log.warning("cannot use the broker: %s", problem)
            else:
                log.warning("the broker connection is back")
            self._problem = problem

    def _on_connect_fail(self, *_a) -> None:
        # paho does not say why, so look once in a while, off the network thread
        if self._diagnosing.is_set() or time.monotonic() - self._last_diagnosis < 30:
            return
        self._diagnosing.set()

        def work() -> None:
            try:
                self._report(diagnose(*self._where))
            except Exception:  # noqa: BLE001 - a diagnosis must never harm the connection
                pass
            finally:
                self._last_diagnosis = time.monotonic()
                self._diagnosing.clear()

        threading.Thread(target=work, daemon=True).start()

    def _on_connect(self, _c=None, _u=None, _f=None, reason=None, *_a) -> None:
        if reason is not None and getattr(reason, "is_failure", False):
            self._report(f"the broker refused the login or the connection: {reason}")
            return
        self._report(None)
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
