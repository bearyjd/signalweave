"""A node that cannot reach its broker, and commands it refuses, must say so (edge log and status)."""
import logging
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport, MqttTransport, diagnose

ROOT = Path(__file__).resolve().parent.parent
needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


def secrets(dest):
    done = subprocess.run([sys.executable, str(ROOT / "scripts/init_secrets.py"), str(dest), "--node", "n"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return dest


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TlsServer:
    """Accepts connections, completes the TLS handshake, then hangs up (a broker that dislikes the login)."""

    def __init__(self, certdir, tls=True):
        self.sock = socket.socket()
        self.sock.bind(("0.0.0.0", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.ctx = None
        if tls:
            self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.ctx.load_cert_chain(certdir / "broker.crt", certdir / "broker.key")
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                (self.ctx.wrap_socket(conn, server_side=True) if self.ctx else conn).close()
            except (ssl.SSLError, OSError):
                conn.close()

    def close(self):
        self.sock.close()


@needs_openssl
def test_the_reason_a_broker_cannot_be_used_is_named(tmp_path):
    good, other = secrets(tmp_path / "good"), secrets(tmp_path / "other")
    server = TlsServer(good)
    try:
        ca = str(good / "ca.crt")
        assert "works; the broker closed the MQTT session" in diagnose("127.0.0.1", server.port, ca)
        wrong_ca = diagnose("127.0.0.1", server.port, str(other / "ca.crt"))
        assert "certificate is not accepted" in wrong_ca and "issuer" in wrong_ca
        assert "mismatch" in diagnose("127.0.0.2", server.port, ca)  # a name the certificate does not list
        assert "cannot be read" in diagnose("127.0.0.1", server.port, str(tmp_path / "missing.crt"))
        plain = TlsServer(good, tls=False)
        try:
            assert "TCP connection" in diagnose("127.0.0.1", plain.port, None)
            assert "handshake failed" in diagnose("127.0.0.1", plain.port, ca)  # TLS to a plain port
        finally:
            plain.close()
    finally:
        server.close()
    assert "refused" in diagnose("127.0.0.1", free_port(), None)
    assert "cannot resolve" in diagnose("no-such-host.invalid", 8883, None)


def test_the_diagnosis_is_one_short_line_without_secrets():
    text = diagnose("no-such-host.invalid", 8883, None)
    assert "\n" not in text and len(text) < 200


def test_an_unreachable_broker_shows_up_as_a_problem_and_in_the_node_status(caplog):
    pytest.importorskip("paho")
    port = free_port()
    with caplog.at_level(logging.WARNING, logger="signalweave.edge.transport"):
        t = MqttTransport("127.0.0.1", port, client_id="n")
        try:
            for _ in range(80):
                if t.problem:
                    break
                time.sleep(0.1)
            assert t.problem and "refused" in t.problem
            node = EdgeNode("n", [], PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), t,
                            require_ack=True)  # MQTT requires it (ADR-0012)
            assert "refused" in node.status()["broker_problem"]
        finally:
            t._c.loop_stop()
    assert sum("cannot use the broker" in r.message for r in caplog.records) == 1  # said once, not per retry


def test_refused_commands_are_counted_and_logged_at_powers_of_ten(caplog):
    node = EdgeNode("n", [], PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), MemoryTransport())
    with caplog.at_level(logging.WARNING, logger="signalweave.edge.node"):
        for _ in range(12):
            node._refused("bad_signature")
        node._refused("replay")
    said = [r.message for r in caplog.records]
    assert len(said) == 3 and "(1 so far)" in said[0] and "(10 so far)" in said[1] and "replay" in said[2]
    assert node.status()["commands_refused"] == {"bad_signature": 12, "replay": 1}
    assert node.status()["broker_problem"] is None
