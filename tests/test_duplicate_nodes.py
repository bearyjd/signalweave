"""Two installs with one node id: their events must not collide, and both ends must say so (ADR-0016)."""
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_edge import main as edge_main
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_edge.instance import MAX_INSTANCE, load_instance
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import TAKEN_OVER_PROBLEM, MemoryTransport, MqttTransport
from signalweave_events import make_event
from signalweave_events.privacy import violation

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


def edge(instance, *, node="n"):
    cfg = EdgeConfig(node_id=node)
    transport = MemoryTransport()
    n = EdgeNode(node, build_adapters(cfg, instance), PrivacyFilter(PrivacyPolicy("production", frozenset()), node),
                 Spool(), transport, status_s=300, instance=instance)
    n.start()
    return n, transport


def run_pair(first, second):
    """Both edges feed one core for an hour. Returns the core, what each sent and core's answers."""
    core, outcomes, sent = CoreService(), [], []
    for instance in (first, second):
        node, transport = edge(instance)
        sent.append(transport)
        transport.subscribers.append(
            lambda _t, payload: outcomes.append(core.ingest(payload, datetime(2026, 1, 5, 13, tzinfo=timezone.utc))))
        for minute in range(60):
            node.tick(T0 + timedelta(minutes=minute))
    return core, [[json.loads(p) for _, p in t.log] for t in sent], outcomes


def stored(core):
    return core.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def test_two_installs_with_one_node_id_no_longer_lose_each_others_events():
    core, (a, b), outcomes = run_pair(11, 22)
    assert {e["event_type"] for e in a} >= {"gps.fix", "rf.band_power", "weather.observation", "sensor.health",
                                            "sensor.adapter", "sensor.zones", "node.status"}
    assert outcomes == ["accepted"] * (len(a) + len(b)) and stored(core) == len(a) + len(b)
    assert not {e["event_id"] for e in a} & {e["event_id"] for e in b}


def test_without_instance_numbers_the_collision_is_silent():
    core, (a, b), outcomes = run_pair(0, 0)  # the behaviour before ADR-0016
    shared = {e["event_id"] for e in a} & {e["event_id"] for e in b}
    assert outcomes.count("duplicate") == len(shared) and stored(core) == len(a) + len(b) - len(shared)
    # everything but the status reports (their ids are per process) collided
    assert len(shared) == sum(e["event_type"] != "node.status" for e in a) > 100


def ids(node, transport):
    for minute in range(10):
        node.tick(T0 + timedelta(minutes=minute))
    return [e["event_id"] for e in (json.loads(p) for _, p in transport.log) if e["event_type"] != "node.status"]


def test_a_restarted_edge_makes_its_own_ids_again_and_another_install_does_not(tmp_path):
    kept, other = str(tmp_path / "spool.db.instance"), str(tmp_path / "other.instance")
    first, was_kept = load_instance(kept)
    assert was_kept and 0 < first <= MAX_INSTANCE and load_instance(kept) == (first, True)
    assert os.stat(kept).st_mode & 0o777 == 0o600 and load_instance(other)[0] != first
    before = ids(*edge(load_instance(kept)[0]))
    assert ids(*edge(load_instance(kept)[0])) == before
    assert not set(ids(*edge(load_instance(other)[0]))) & set(before)


@pytest.mark.parametrize("content", ["", "junk", "0", "-5", str(MAX_INSTANCE + 1)])
def test_an_instance_file_with_no_usable_number_is_replaced(tmp_path, content):
    path = tmp_path / "i"
    path.write_text(content)
    number, kept = load_instance(str(path))
    assert kept and 0 < number <= MAX_INSTANCE and load_instance(str(path)) == (number, True)
    assert [p.name for p in tmp_path.iterdir()] == ["i"]  # no temporary file left behind


def test_a_node_that_cannot_keep_its_number_says_so_and_still_runs(tmp_path, caplog):
    path = str(tmp_path / "no-such-dir" / "i")  # fails for root too, unlike a read-only directory
    with caplog.at_level(logging.WARNING, logger="signalweave.edge"):
        first, second = load_instance(path), load_instance(path)
    assert first[0] != second[0] and not first[1] and not second[1]
    assert all(0 < n <= MAX_INSTANCE for n, _ in (first, second))
    assert len([r for r in caplog.records if "instance number" in r.message]) == 2


@pytest.mark.parametrize("taken,expected_other", [("777\n", True), ("junk", False)])
def test_two_edges_starting_at_once_agree_on_one_number(tmp_path, monkeypatch, taken, expected_other):
    path = tmp_path / "i"
    link = os.link

    def beaten_to_it(src, dst):
        path.write_text(taken)  # the other process stores its file between our read and our write
        link(src, dst)

    monkeypatch.setattr(os, "link", beaten_to_it)
    number, kept = load_instance(str(path))
    assert kept and (number == 777) is expected_other and int(path.read_text()) == number
    assert [p.name for p in tmp_path.iterdir()] == ["i"]


def test_a_filesystem_without_hard_links_still_keeps_the_number(tmp_path, monkeypatch):
    def refuse(*_a):
        raise PermissionError("no hard links here")

    monkeypatch.setattr(os, "link", refuse)
    number, kept = load_instance(str(tmp_path / "i"))
    assert kept and load_instance(str(tmp_path / "i")) == (number, True)


def run_main(monkeypatch, env):
    """One tick of the edge process as `python -m signalweave_edge.main` wires it. Returns what it published."""
    transport = MemoryTransport()
    monkeypatch.setattr(edge_main, "MqttTransport", lambda *_a, **_kw: transport)
    monkeypatch.setattr(edge_main.signal, "signal", lambda *_a: None)

    class Enough(Exception):
        pass

    def stop(_seconds):
        raise Enough

    monkeypatch.setattr(edge_main.time, "sleep", stop)
    monkeypatch.setattr(sys, "argv", ["edge"])
    monkeypatch.setattr(os, "environ", env)
    with pytest.raises(Enough):
        edge_main.main()
    return [json.loads(p) for _, p in transport.log]


def sensor_ids_and_instance(sent):
    ids = sorted(e["event_id"] for e in sent if e["event_type"] != "node.status")
    return ids, next(e["metadata"]["instance"] for e in sent if e["event_type"] == "node.status")


def test_a_number_that_is_not_kept_stays_out_of_event_ids(monkeypatch, tmp_path):
    unkept = {"SW_SPOOL_PATH": ":memory:"}
    first, one = sensor_ids_and_instance(run_main(monkeypatch, unkept))
    again, two = sensor_ids_and_instance(run_main(monkeypatch, unkept))
    assert len(first) > 10 and first == again  # a restarted sim edge is still deduplicated
    assert one and two and one != two  # reported all the same
    assert first == sensor_ids_and_instance(run_main(monkeypatch, {
        "SW_SPOOL_PATH": ":memory:", "SW_INSTANCE_FILE": str(tmp_path / "no-such-dir" / "i")}))[0]
    kept = {"SW_SPOOL_PATH": ":memory:", "SW_INSTANCE_FILE": str(tmp_path / "i")}
    salted, number = sensor_ids_and_instance(run_main(monkeypatch, kept))
    assert number == int((tmp_path / "i").read_text()) and not set(salted) & set(first)
    assert sensor_ids_and_instance(run_main(monkeypatch, kept)) == (salted, number)


@pytest.mark.parametrize("bad", [[1], {}, "7", True, 1.0, 1.5, 0, -3, 2**31, 10**400, None])
def test_a_lab_core_survives_reports_of_any_shape(bad):
    core = CoreService(profile="lab")  # stores synthetic events without checking their metadata
    for i in range(6):  # alternating with a good number, so that the bad one is really compared
        meta = {"instance": bad if i % 2 else 5, "remote_settings": bad, "spool_backlog": bad, "extra": bad}
        d = json.loads(report(1, T0 + timedelta(minutes=i)))
        d["metadata"] = meta
        assert core.ingest(json.dumps(d), T0 + timedelta(minutes=i)) == "accepted"
    (node,) = core.node_status(T0 + timedelta(minutes=6))
    assert node["conflict"] is False and "extra" not in node
    assert node["remote_settings"] is (bad if isinstance(bad, bool) else None)
    numbers = (node["instance"], node["spool_backlog"])
    assert all(n is None or (type(n) in (int, float) and abs(n) < 1e13) for n in numbers)
    json.dumps(node, allow_nan=False)  # what the API sends


def test_only_simulated_adapters_take_the_number_into_their_ids():
    cfg = EdgeConfig(adapters=[{"type": "sim-weather", "id": "wx"}, {"type": "gpsd", "id": "gps"}])
    sim, real = build_adapters(cfg, 7)
    assert sim.config["id_salt"] == "7" and "id_salt" not in real.config
    assert "id_salt" not in build_adapters(cfg)[0].config


def report(instance, at, *, sensor="n-supervisor", node="n", **extra):
    return json.dumps(make_event(
        sensor_id=sensor, node_id=node, event_type="node.status", when=at, adapter="edge-supervisor",
        synthetic=True, stage="aggregate", retention_category="short",
        metadata={"remote_settings": False, "commands_refused": 0, "instance": instance, **extra}).to_dict())


def feed(core, instances, *, start=0, **kw):
    """One report a minute, arriving in this order."""
    for i, instance in enumerate(instances, start):
        at = T0 + timedelta(minutes=i)
        assert core.ingest(report(instance, at, **kw), at) == "accepted"
    return at


def conflicts(core):
    return [detail for _, kind, detail in core.audit_log() if kind == "node.conflict"]


def test_alternating_reports_are_flagged_once_and_the_flag_clears():
    core = CoreService()
    last = feed(core, [1, 2, 1])
    assert core.node_status(last)[0]["conflict"] is False  # one return can be a late retry
    last = feed(core, [2, 1, 2, 1], start=3)
    assert core.node_status(last)[0]["conflict"] is True and conflicts(core) == [{"node": "n"}]
    assert core.verify_audit()
    # minutes 3 to 6 hold the last pattern with two returns; the flag goes when minute 3 is 30 minutes old
    assert core.node_status(last + timedelta(minutes=27))[0]["conflict"] is True
    assert core.node_status(last + timedelta(minutes=28))[0]["conflict"] is False
    feed(core, [1, 2, 1, 2], start=70)  # an hour after the first record: said again
    assert conflicts(core) == [{"node": "n"}] * 2


@pytest.mark.parametrize("instances", [[1, 1, 2, 2], [1, 2, 1], [1, 1, 1, 1], [1, 2, 3, 4], [0, 5, 0, 5, 0]],
                         ids=["reinstall", "late-retry", "one-install", "restarts-without-a-file", "no-number"])
def test_what_is_not_two_live_installs_is_not_flagged(instances):
    core = CoreService()
    last = feed(core, instances)
    assert core.node_status(last)[0]["conflict"] is False and not conflicts(core)


def test_only_recent_supervisor_reports_of_that_node_count():
    core = CoreService()
    feed(core, [1, 2, 1, 2], sensor="n-tank")  # a plugin must not speak for the node
    feed(core, [1, 1], node="m", sensor="m-supervisor")
    last = feed(core, [2, 2], node="o", sensor="o-supervisor")
    assert not any(n["conflict"] for n in core.node_status(last)) and not conflicts(core)
    feed(core, [1, 2], start=10)
    last = feed(core, [1, 2], start=60)  # the earlier pair arrived too long ago
    assert not core.node_conflict("n", last)
    last = feed(core, [1, 2, 1] + [2] * 10, start=70)  # only the last 12 to arrive are looked at
    assert not core.node_conflict("n", last)


def test_a_clock_stepping_back_neither_keeps_old_reports_nor_says_it_again_for_a_small_step():
    core = CoreService()
    last = feed(core, [1, 2, 1, 2])
    assert core.node_conflict("n", last) and conflicts(core) == [{"node": "n"}]
    # under a second back is the same moment: still flagged, and not recorded a second time
    at = last - timedelta(seconds=0.5)
    assert core.ingest(report(1, at), at) == "accepted"
    assert core.node_conflict("n", at) and conflicts(core) == [{"node": "n"}]
    # two hours back: what arrived "in the future" is not recent, so it cannot hold the flag up for ever
    assert not core.node_conflict("n", last - timedelta(hours=2))
    last = feed(core, [1, 2, 1, 2], start=-120)  # reports that arrive after the step flag it again, on the record
    assert core.node_conflict("n", last) and conflicts(core) == [{"node": "n"}] * 2


def test_a_redelivered_report_adds_nothing():
    core = CoreService()
    payloads = [report(n, T0 + timedelta(minutes=i)) for i, n in enumerate([1, 2])]
    assert [core.ingest(p, T0) for p in payloads * 3] == ["accepted"] * 2 + ["duplicate"] * 4
    assert not core.node_conflict("n", T0)


def test_data_time_and_arrival_time_are_kept_apart():
    core = CoreService()
    last = feed(core, [1, 2, 1, 2])
    ahead = last + timedelta(days=3)  # a dashboard whose reference time is data time
    assert core.node_status(ahead)[0]["conflict"] is False
    assert core.node_status(ahead, arrived_by=last)[0]["conflict"] is True


def test_the_report_carries_the_number_and_the_takeover_count_as_numbers_only():
    node, transport = edge(4242)
    transport.session_takeovers = 2
    node.tick(T0)
    event = next(e for e in (json.loads(p) for _, p in transport.log) if e["event_type"] == "node.status")
    assert (event["metadata"]["instance"], event["metadata"]["session_takeovers"]) == (4242, 2)
    assert violation(event) is None
    for key in ("instance", "session_takeovers"):
        for bad in ("4242", True):
            assert violation({**event, "metadata": {**event["metadata"], key: bad}}) == "unregistered_metadata"
    core = CoreService()
    assert core.ingest(json.dumps(event), T0) == "accepted"
    assert core.node_status(T0)[0]["instance"] == 4242 and core.node_status(T0)[0]["session_takeovers"] == 2


class Reason:
    def __init__(self, value):
        self.value = value


def test_three_session_takeovers_in_five_minutes_are_reported_once(monkeypatch, caplog):
    pytest.importorskip("paho")
    from signalweave_edge import transport as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    # there is no broker: only the disconnect callback is driven here, so no diagnosis may run beside it
    monkeypatch.setattr(MqttTransport, "_on_connect_fail", lambda self, *_a: None)
    t = MqttTransport("127.0.0.1", 1, client_id="n")
    t._c.loop_stop()

    def drop(value, *, later=10.0):
        clock[0] += later
        t._c.on_disconnect(t._c, None, None, Reason(value), None)

    with caplog.at_level(logging.WARNING, logger="signalweave.edge.transport"):
        for other in (0, 128, 139, 141, 0, 128):
            drop(other)
        assert t.problem is None and t.session_takeovers == 0
        drop(142), drop(142)
        assert t.problem is None
        drop(142)
        assert t.problem == TAKEN_OVER_PROBLEM
        t._on_connect()  # reconnecting does not end the fight
        drop(142), drop(142)
        assert t.problem == TAKEN_OVER_PROBLEM and t.session_takeovers == 5
        assert sum(TAKEN_OVER_PROBLEM in r.message for r in caplog.records) == 1
        clock[0] += 301
        assert t.problem is None  # quiet for five minutes
        drop(142), drop(142), drop(142)
        assert sum(TAKEN_OVER_PROBLEM in r.message for r in caplog.records) == 2
    assert not any("is back" in r.message for r in caplog.records)
