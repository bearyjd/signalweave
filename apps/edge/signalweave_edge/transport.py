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


class Backpressure(ConnectionError):
    """Nothing more can be handed over right now: the publish window is full or the link is not moving."""


class Transport(abc.ABC):
    pipelined = False  # True: publish() only hands over; drain_published() reports what the broker acknowledged
    confirms_delivery = True  # False: an accepted publish proves nothing, so core's acknowledgement is required
    publish_window = 500
    stalled = 0
    publish_refused = 0
    session_takeovers = 0  # times the broker gave this node's session to another client

    @abc.abstractmethod
    def publish(self, topic: str, payload: bytes, token: int | None = None) -> None:
        """Deliver payload or raise. Must not silently drop. `token` names it in in_flight/drain_published."""

    def window_free(self) -> int:
        """How many more publishes may be handed over now."""
        return self.publish_window

    def in_flight(self) -> set[int]:
        """Tokens handed over and not yet reported by drain_published: not to be handed over again."""
        return set()

    def drain_published(self) -> list[int]:
        """Tokens the broker has acknowledged since the last call (pipelined transports only)."""
        return []

    def drain_acks(self) -> list[str | tuple[str, str | None]]:
        """What core has answered since the last call, as event ids or (event id, outcome); empty if acks are
        not used."""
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
        self.acks: list[str | tuple[str, str | None]] = []
        self.commands: list[bytes] = []

    def drain_commands(self) -> list[bytes]:
        out, self.commands = self.commands, []
        return out

    def drain_acks(self) -> list[str | tuple[str, str | None]]:
        out, self.acks = self.acks, []
        return out

    def publish(self, topic: str, payload: bytes, token: int | None = None) -> None:
        if not self.up:
            raise ConnectionError("simulated network outage")
        self.log.append((topic, payload))
        for sub in self.subscribers:
            sub(topic, payload)


class MqttTransport(Transport):
    """MQTT v5 publisher (QoS 1). Connects in the background, so an unreachable broker never
    blocks the node; publish() raises until connected and the spool retries.

    publish() never waits (ADR-0012). At most `publish_window` messages may be without a PUBACK, and nothing
    new is handed over while the oldest of them is older than `stall_s`, so a dead link that the keepalive
    has not noticed yet takes at most one window.

    Threads: paho holds its own mutex while it calls on_publish and takes the same mutex inside publish(), so
    no lock of ours may be held across publish(). The callbacks therefore only append to `_events`; every
    other piece of window state belongs to the node thread."""

    pipelined = True
    confirms_delivery = False  # a PUBACK says the broker has it, not that core stored it
    MAX_WINDOW = 20  # paho's default in-flight limit: beyond it the client holds messages back
    stall_s = 2.0
    stale_s = 90.0

    def __init__(self, host: str, port: int = 8883, *, client_id: str, username: str | None = None,
                 password: str | None = None, cafile: str | None = None,
                 ack_topic: str | None = None, command_topic: str | None = None, window: int = 16) -> None:
        import paho.mqtt.client as mqtt  # optional dependency (extra: mqtt)

        self._c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id,
                              protocol=mqtt.MQTTv5)
        if username:
            self._c.username_pw_set(username, password)
        if cafile:
            self._c.tls_set(ca_certs=cafile)
        self._configured_window = min(max(window, 1), self.MAX_WINDOW)
        self.publish_window = self._configured_window  # shrinks when entries go stale, grows back on PUBACKs
        self._c.max_queued_messages_set(2 * self._configured_window)
        self._clock = time.monotonic
        # From the network thread, in order: (mid, reason code, time) for a PUBACK,
        # (None, "up" or "down", time) for the connection.
        self._events: deque[tuple] = deque()
        self._sent: dict[int, tuple[int | None, float]] = {}  # mid -> (token, sent_at)
        self._published: list[int] = []  # acknowledged tokens not yet drained
        self._halved_at = float("-inf")  # when stale entries last narrowed the window
        self._down = False
        self._queue_full_rc = mqtt.MQTT_ERR_QUEUE_SIZE
        self._ack_topic = ack_topic
        self._command_topic = command_topic
        self._commands: deque[bytes] = deque(maxlen=8)  # core sends again until it is answered
        self._acks: deque[str | tuple[str, str | None]] = deque()  # appended by the network thread, drained by the node
        self._c.on_message = self._on_message
        self._c.on_connect = self._on_connect
        self._c.on_connect_fail = self._on_connect_fail
        self._c.on_disconnect = self._on_disconnect
        self._c.on_publish = self._on_publish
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
        self._events.append((None, "down", self._clock()))  # first, whatever the reason: stops the window's clocks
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
        self._events.append((None, "up", self._clock()))  # paho sends the unacknowledged ones again, same mid
        if self._ack_topic:
            self._c.subscribe(self._ack_topic, qos=1)
        if self._command_topic:
            self._c.subscribe(self._command_topic, qos=1)

    def _on_publish(self, _c, _u, mid: int, reason_code=0, *_a) -> None:
        # paho's mutex is held here: take no lock and call no paho method.
        self._events.append((mid, getattr(reason_code, "value", reason_code), self._clock()))

    def drain_commands(self) -> list[bytes]:
        return [self._commands.popleft() for _ in range(len(self._commands))]

    def _on_message(self, _c, _u, msg) -> None:
        if self._command_topic and msg.topic == self._command_topic:
            self._commands.append(bytes(msg.payload))
            return
        try:
            ack = json.loads(msg.payload)
            event_id = ack["event_id"]
        except (ValueError, KeyError, TypeError):
            return
        if isinstance(event_id, str):
            outcome = ack.get("outcome")
            self._acks.append((event_id, outcome if isinstance(outcome, str) else None))

    def drain_acks(self) -> list[str | tuple[str, str | None]]:
        return [self._acks.popleft() for _ in range(len(self._acks))]

    # -- the publish window: everything below runs on the node thread ----------
    def _collect(self) -> None:
        while self._events:
            mid, what, at = self._events.popleft()
            if mid is None:
                self._down = what == "down"
                if not self._down:  # the stall and stale clocks restart; no place in the window is freed
                    self._sent = {m: (token, max(sent_at, at)) for m, (token, sent_at) in self._sent.items()}
                continue
            entry = self._sent.pop(mid, None)
            if entry is None:  # not ours, or already given up on
                continue
            token = entry[0]
            if what >= 0x80:  # refused: the place is free, the spool offers the event again after retry_after
                self.publish_refused += 1
            else:  # however late: on a link slower than stall_s the window must still grow back
                self.publish_window = min(self.publish_window + 1, self._configured_window)
            if token is not None:
                self._published.append(token)

    def _running(self) -> bool:
        """The stall and stale clocks run only while connected."""
        return not self._down and self._c.is_connected()

    def _expire(self) -> None:
        if not self._running():
            return
        now = self._clock()
        old = [mid for mid, (_, sent_at) in self._sent.items() if now - sent_at > self.stale_s]
        if not old:
            return
        for mid in old:
            del self._sent[mid]
        self.stalled += len(old)
        # One stall expires the entries over several flushes: halve once for all of them.
        if now - self._halved_at >= self.stale_s:
            self._halved_at = now
            self.publish_window = max(1, self.publish_window // 2)

    def window_free(self) -> int:
        self._collect()
        if self._sent and self._running():
            if self._clock() - min(sent_at for _, sent_at in self._sent.values()) > self.stall_s:
                return 0
        return max(0, self.publish_window - len(self._sent))

    def in_flight(self) -> set[int]:
        # includes what is acknowledged but not drained yet, or the caller would send it again
        return {token for token, _ in self._sent.values() if token is not None} | set(self._published)

    def drain_published(self) -> list[int]:
        self._collect()
        self._expire()
        out, self._published = self._published, []
        return out

    def publish(self, topic: str, payload: bytes, token: int | None = None) -> None:
        # Refuse while offline: paho would queue the message itself and every spool retry would
        # add another copy to that in-memory queue.
        if not self._c.is_connected():
            raise ConnectionError("MQTT not connected")
        if not self.window_free():
            raise Backpressure("MQTT publish window is full or the link is not moving")
        sent_at = self._clock()
        info = self._c.publish(topic, payload, qos=1)  # no lock of ours is held here
        if info.rc == self._queue_full_rc:
            raise Backpressure("MQTT client queue is full")
        # Any other result, "no connection" included, means paho has kept the message and will send it.
        # A PUBACK that is already in `_events` is matched at the next _collect.
        self._sent[info.mid] = (token, sent_at)
