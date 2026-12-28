"""A node that cannot reach its broker, and commands it refuses, must say so (edge log and status)."""
import hashlib
import json
import logging
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_adapter_env import SimWeather
from signalweave_core import CoreService
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport, MqttTransport, diagnose
from signalweave_events import format_ts, make_event, validate_event
from signalweave_events.commands import sign
from signalweave_events.privacy import violation
from signalweave_sim import Scenario, run_scenario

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


def test_refused_commands_are_counted_and_logged_at_powers_of_ten(caplog, logged):
    node = EdgeNode("n", [], PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), MemoryTransport())
    with caplog.at_level(logging.WARNING, logger="signalweave.edge.node"):
        for _ in range(12):
            node._refused("bad_signature")
        node._refused("replay")
    said = [r.message for r in logged("signalweave.edge")]
    assert len(said) == 3 and "(1 so far)" in said[0] and "(10 so far)" in said[1] and "replay" in said[2]
    assert node.status()["commands_refused"] == {"bad_signature": 12, "replay": 1}
    assert node.status()["broker_problem"] is None


# -- node.status: the server can tell "settings pushes off" from "offline" ------------------------------

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
KEY = b"k" * 40


def status_node(remote=True, status_s=300):
    transport = MemoryTransport()
    node = EdgeNode("n", [SimWeather("n-wx", "n", {"seed": 1})],
                    PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), transport,
                    remote=RemoteControl(KEY, RemoteState()) if remote else None, command_clock=lambda: T0,
                    status_s=status_s)
    node.start()
    return node, transport


def sent_statuses(transport):
    return [e for e in (json.loads(p) for _, p in transport.log) if e["event_type"] == "node.status"]


def command(seq, *, key=KEY, node="n"):
    return sign(key, {"v": 1, "id": "c" * 32, "node": node, "seq": seq, "set": {},
                      "expires": format_ts(T0 + timedelta(hours=1))})


@pytest.mark.parametrize("remote", [True, False])
def test_a_node_says_whether_it_takes_settings_at_start_and_then_every_interval(remote):
    node, transport = status_node(remote)
    for seconds in (0, 60, 299, 300, 360, 600):
        node.tick(T0 + timedelta(seconds=seconds))
    said = sent_statuses(transport)
    assert [e["timestamp"] for e in said] == [format_ts(T0 + timedelta(seconds=s)) for s in (0, 300, 600)]
    assert [e["metadata"]["started"] for e in said] == [True, False, False]
    assert all(e["metadata"]["remote_settings"] is remote for e in said)
    first = said[0]
    assert (first["sensor_id"], first["stage"], first["privacy_class"], first["retention_category"]) == (
        "n-supervisor", "aggregate", "operational", "short")
    assert first["provenance"]["synthetic"] is True
    key = f"n:status:{node._boot}:1:{int(T0.timestamp())}:True"
    assert first["event_id"] == hashlib.sha1(key.encode()).hexdigest()[:32]


def test_status_is_off_unless_asked_for():
    node, transport = status_node(status_s=0)
    for seconds in (0, 600, 90_000):
        node.tick(T0 + timedelta(seconds=seconds))
    assert transport.log and not sent_statuses(transport)


def test_the_next_status_counts_refused_commands_by_reason():
    node, transport = status_node()
    transport.commands.append(command(5))  # genuine and applied, so that the next one with a lower number is a replay
    node.tick(T0)
    transport.commands += [command(6, key=b"x" * 40), command(7, node="other"), command(4)]
    node.tick(T0 + timedelta(seconds=300))
    meta = sent_statuses(transport)[-1]["metadata"]
    assert meta["commands_refused"] == 3
    assert (meta["refused_bad_signature"], meta["refused_wrong_node"], meta["refused_replay"],
            meta["refused_bad_format"]) == (1, 1, 1, 0)


def test_the_status_reports_the_spool_and_what_the_privacy_filter_dropped():
    node, transport = status_node()
    transport.up = False
    node.privacy.dropped.update({"invalid_label": 1, "unregistered_metadata": 2})
    node.spool.evicted = 4
    node.tick(T0)
    node.tick(T0 + timedelta(seconds=300))
    transport.up = True
    node.flush()
    meta = sent_statuses(transport)[-1]["metadata"]
    assert meta["privacy_dropped"] == 3 and meta["spool_evicted"] == 4 and meta["spool_backlog"] > 0


def test_the_status_passes_the_policy_and_nothing_else_does():
    node, transport = status_node()
    node.tick(T0)
    event = sent_statuses(transport)[0]
    assert validate_event(event) == [] and violation(event) is None
    for bad in ({"remote_settings": "yes"}, {"extra": 1}, {"commands_refused": "none"}, {"started": 1}):
        assert violation({**event, "metadata": {**event["metadata"], **bad}}) == "unregistered_metadata"
    for required in ("remote_settings", "commands_refused"):
        meta = {k: v for k, v in event["metadata"].items() if k != required}
        assert violation({**event, "metadata": meta}) == "unregistered_metadata"


# counted by running the same scenario on main before node.status existed; since then, one `sensor.lines` an hour for
# each camera says how many zones there are
EVENTS_WITHOUT_STATUS = {
    "gps.fix": 288, "rf.band_power": 576, "rf.spectrum": 384, "sensor.adapter": 192, "sensor.health": 1152,
    "sensor.lines": 96, "sensor.zones": 96, "vision.person.detected": 7, "vision.vehicle.entered": 16,
    "vision.vehicle.exited": 15,
    "weather.observation": 288}


def test_status_off_leaves_a_two_day_scenario_as_it_was():
    counts = run_scenario(Scenario(days=2, tick_s=600, period_s=600)).core.storage_stats()["events_by_type"]
    assert counts == EVENTS_WITHOUT_STATUS


def test_core_keeps_the_latest_report_marks_it_stale_and_does_not_count_it_as_a_sensor():
    node, transport = status_node()
    node.tick(T0)
    node.remote = None
    node.tick(T0 + timedelta(seconds=300))
    core = CoreService()
    for _, payload in transport.log:
        event = json.loads(payload)
        if event["event_type"] == "node.status":
            event["retention_category"] = "long"  # a sender cannot make it stay longer
        assert core.ingest(json.dumps(event), T0 + timedelta(seconds=300), source_node="n") == "accepted"
    assert "n-wx" in core.sensor_status(T0) and "n-supervisor" not in core.sensor_status(T0)
    assert {e["retention_category"] for e in core.events("node.status")} == {"short"}
    (report,) = core.node_status(T0 + timedelta(seconds=600))
    assert report["node_id"] == "n" and report["reported"] == format_ts(T0 + timedelta(seconds=300))
    assert report["remote_settings"] is False and report["stale"] is False and report["commands_refused"] == 0
    assert core.node_status(T0 + timedelta(seconds=1201))[0]["stale"] is True


class Emits(SimWeather):
    """A weather sensor that, instead, reports whatever it is told to on each poll."""

    def __init__(self, **event):
        super().__init__("n-wx", "n", {"seed": 1})
        self.event = event

    def poll(self, now):
        args = dict(sensor_id="n-wx", node_id="n", event_type="weather.observation", when=now, adapter="sim-weather",
                    synthetic=True, metadata={"temp_c": 1.0})
        return [make_event(**{**args, **self.event})]


@pytest.mark.parametrize("event,dropped", [({"zone": "hidden"}, 0), ({"metadata": {"temp_c": "warm"}}, 1)])
def test_the_status_counts_this_ticks_privacy_drops_but_never_those_in_masked_zones(event, dropped):
    transport = MemoryTransport()
    node = EdgeNode("n", [Emits(**event)], PrivacyFilter(PrivacyPolicy("production", frozenset({"hidden"})), "n"),
                    Spool(), transport, status_s=300)
    node.start()
    node.tick(T0)
    assert sum(node.privacy.dropped.values()) == 1
    assert sent_statuses(transport)[0]["metadata"]["privacy_dropped"] == dropped


def test_events_already_acknowledged_are_not_counted_as_backlog():
    transport = MemoryTransport()
    node = EdgeNode("n", [SimWeather("n-wx", "n", {"seed": 1})],
                    PrivacyFilter(PrivacyPolicy("production", frozenset()), "n"), Spool(), transport,
                    require_ack=True, status_s=300)
    node.start()
    node.tick(T0)
    transport.drain_acks = lambda: [json.loads(p)["event_id"] for _, p in transport.log]  # they arrive just now
    node.tick(T0 + timedelta(seconds=300))
    assert sent_statuses(transport)[-1]["metadata"]["spool_backlog"] == 0


def test_status_ids_differ_when_the_clock_repeats_a_second():
    node, transport = status_node()
    for seconds in (0, -600, 0):  # the clock steps back and comes by the same second again
        node.tick(T0 + timedelta(seconds=seconds))
    other, after_restart = status_node()
    other.tick(T0)
    ids = [e["event_id"] for e in sent_statuses(transport) + sent_statuses(after_restart)]
    assert len(ids) == 4 and len(set(ids)) == 4


def status_event(sensor, when, *, remote, **extra):
    return json.dumps(make_event(
        sensor_id=sensor, node_id="n", event_type="node.status", when=when, adapter="edge-supervisor",
        synthetic=True, stage="aggregate", retention_category="short",
        metadata={"remote_settings": remote, "commands_refused": 0, **extra}).to_dict())


def test_the_report_that_arrived_last_wins_even_with_an_earlier_timestamp():
    core = CoreService()
    for when, remote in ((T0, True), (T0 - timedelta(hours=1), False)):  # the node's clock stepped back
        assert core.ingest(status_event("n-supervisor", when, remote=remote), T0) == "accepted"
    (report,) = core.node_status(T0)
    assert report["remote_settings"] is False and report["reported"] == format_ts(T0 - timedelta(hours=1))


def test_only_the_supervisors_own_report_counts():
    core = CoreService()
    assert core.ingest(status_event("n-supervisor", T0, remote=False), T0) == "accepted"
    assert core.ingest(status_event("n-tank", T0 + timedelta(seconds=1), remote=True), T0) == "accepted"
    assert core.node_status(T0)[0]["remote_settings"] is False


def test_no_adapter_may_take_the_supervisors_id():
    with pytest.raises(ValueError, match="reserved"):
        build_adapters(EdgeConfig(adapters=[{"type": "sim-weather", "id": "supervisor"}]))


def reported_remote(*reports, profile="production"):
    """What core says after these (timestamp offset in s, remote_settings, extra keys) arrive in this order."""
    core = CoreService(profile=profile)
    for offset, remote, extra in reports:
        event = status_event("n-supervisor", T0 + timedelta(seconds=offset), remote=remote, **extra)
        assert core.ingest(event, T0 + timedelta(hours=1)) == "accepted"
    return core.node_status(T0)[0]["remote_settings"]


def test_a_report_retried_late_does_not_replace_a_newer_one_of_the_same_run():
    assert reported_remote((600, True, {"boot": 7, "seq": 3}), (300, False, {"boot": 7, "seq": 2})) is True
    # still by seq, not timestamp, when the node's clock has stepped back
    assert reported_remote((0, True, {"boot": 7, "seq": 1}), (-3600, False, {"boot": 7, "seq": 2})) is False


def test_a_restarted_node_wins_over_its_earlier_run_whatever_the_counts():
    assert reported_remote((0, True, {"boot": 7, "seq": 50}), (-3600, False, {"boot": 8, "seq": 1})) is False


@pytest.mark.parametrize("junk", [{"boot": "x", "seq": 9}, {"boot": 7, "seq": "x"}, {"boot": [7], "seq": {}}])
def test_junk_ordering_keys_in_the_lab_profile_fall_back_to_arrival(junk):
    good = {"boot": 7, "seq": 3}
    assert reported_remote((0, True, good), (0, False, junk), profile="lab") is False
    assert reported_remote((0, True, junk), (0, False, good), profile="lab") is False


def test_each_report_carries_its_run_and_a_rising_count():
    node, transport = status_node()
    other, restarted = status_node()
    for seconds in (0, 300):
        node.tick(T0 + timedelta(seconds=seconds))
    other.tick(T0)
    first, second = (e["metadata"] for e in sent_statuses(transport))
    assert first["boot"] == second["boot"] != sent_statuses(restarted)[0]["metadata"]["boot"]
    assert (first["seq"], second["seq"]) == (1, 2) and 1 <= first["boot"] < 2**31
    for key in ("boot", "seq"):
        bad = {**sent_statuses(transport)[0], "metadata": {**first, key: "1"}}
        assert violation(bad) == "unregistered_metadata"
