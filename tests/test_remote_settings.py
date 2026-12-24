"""Settings pushed from the server to a node (ADR-0010)."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_vision import SimVision
from signalweave_core import CoreService
from signalweave_core.mqtt_ingest import publish_commands
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_events import format_ts
from signalweave_events.commands import open_command, sign, validate_settings
from signalweave_sdk import Capabilities, SensorAdapter

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
KEY = b"k" * 40
SQUARE = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]


class KeyFile:
    """Stands in for a key file on disk."""

    def __init__(self, text):
        self.text = text

    def read_text(self):
        if self.text is None:
            raise OSError("no such file")
        return self.text


def at(s):
    return T0 + timedelta(seconds=s)


class Probe(SensorAdapter):
    adapter_name, synthetic = "probe", True

    def __init__(self, sid="s1"):
        super().__init__(sid, "n", {})
        self.polls = self.starts = 0

    def capabilities(self):
        return Capabilities((), 1.0)

    def start(self):
        self.starts += 1
        super().start()

    def poll(self, now):
        self.polls += 1
        return []


def wire(settings, seq=1, *, node="n", expires=None, key=KEY, **extra):
    doc = {"v": 1, "id": "c" * 32, "node": node, "seq": seq, "set": settings,
           "expires": format_ts(expires or at(3600)), **extra}
    return sign(key, doc)


class Rig:
    """One node with a Probe and a simulated camera, a memory transport and (optionally) a state file."""

    def __init__(self, state_path=None, masked=("hidden",), remote=True):
        self.t = MemoryTransport()
        self.probe, self.cam = Probe("s1"), SimVision("cam", "n", {"seed": 1})
        self.state = RemoteState(state_path)
        self.node = EdgeNode("n", [self.probe, self.cam], PrivacyFilter(PrivacyPolicy(
            "production", frozenset(masked)), "n"), Spool(), self.t, heartbeat_s=300,
            remote=RemoteControl(KEY, self.state) if remote else None, command_clock=lambda: at(self.clock))
        self.node.start()
        self.clock = 0

    def tick(self, seconds=10, raw=None):
        self.clock += seconds
        if raw is not None:
            self.t.commands.append(raw)
        before = len(self.t.log)
        self.node.tick(at(self.clock))
        return [json.loads(p) for _, p in self.t.log[before:]]

    def push(self, settings, **kw):
        return self.tick(raw=wire(settings, **kw))


def results(events):
    return [(e["metadata"]["seq"], e["metadata"]["result"], e["metadata"].get("reason"))
            for e in events if e["event_type"] == "node.command"]


# -- the vocabulary and the signature ---------------------------------------
@pytest.mark.parametrize("settings", [
    {"adapters": {"cam": {"enabled": False}}},
    {"zones": {"cam": [{"name": "drive way", "polygon": SQUARE}]}},
    {"adapters": {"a": {"enabled": True}}, "zones": {"cam": [{"name": "yard", "polygon": SQUARE}]}},
])
def test_the_allowed_settings_pass(settings):
    assert validate_settings(settings) is None


@pytest.mark.parametrize("settings", [
    None, {}, [], {"profile": "lab"}, {"masked_zones": []}, {"retention": {"short": 1}},
    {"adapters": {}}, {"adapters": {"cam": {"enabled": "yes"}}},
    {"adapters": {"cam": {"enabled": True, "source": "rtsp://x"}}},          # nothing but on or off
    {"adapters": {"cam": {"type": "camera"}}},                                # no new adapters
    {"adapters": {"bad id!": {"enabled": True}}},
    {"zones": {"cam": []}}, {"zones": {"cam": [{"name": "a", "polygon": SQUARE[:2]}]}},
    {"zones": {"cam": [{"name": "a", "polygon": [[0, 0], [1, 1], [2, 0]]}]}},          # outside the image
    {"zones": {"cam": [{"name": "a", "polygon": [[0, 0], [1, 1], [float("nan"), 0]]}]}},
    {"zones": {"cam": [{"name": "aa:bb:cc:dd:ee:ff", "polygon": SQUARE}]}},        # looks like an address
    {"zones": {"cam": [{"name": "a", "polygon": SQUARE}, {"name": "a", "polygon": SQUARE}]}},
    {"zones": {"cam": [{"name": "a", "polygon": SQUARE, "masks": True}]}},
    {"zones": {"cam": [{"name": f"z{i}", "polygon": SQUARE} for i in range(17)]}},
])
def test_everything_else_is_refused(settings):
    assert validate_settings(settings)


def test_a_command_is_genuine_only_with_the_right_key_node_and_untouched_body():
    raw = wire({"adapters": {"s1": {"enabled": False}}})
    assert open_command(KEY, raw, "n")[1] == "ok"
    assert open_command(b"z" * 40, raw, "n") == (None, "bad_signature")
    assert open_command(KEY, raw, "other") == (None, "wrong_node")
    assert open_command(KEY, raw.replace(b'"enabled":false', b'"enabled":true'), "n") == (None, "bad_signature")
    assert open_command(KEY, raw + b" " * 20000, "n") == (None, "bad_format")
    assert open_command(KEY, b"not json", "n") == (None, "bad_format")
    assert open_command(b"short", raw, "n") == (None, "bad_format")
    unsigned = json.loads(raw)
    del unsigned["mac"]
    assert open_command(KEY, json.dumps(unsigned).encode(), "n") == (None, "bad_format")


# -- the node ---------------------------------------------------------------
def test_a_disabled_adapter_stops_polling_and_says_so_instead_of_looking_dead():
    rig = Rig()
    sent = rig.push({"adapters": {"s1": {"enabled": False}}})
    polls = rig.probe.polls
    assert results(sent) == [(1, "applied", None)]
    assert [e["metadata"]["state"] for e in sent if e["event_type"] == "sensor.health"
            and e["sensor_id"] == "s1"] == ["disabled"]
    beats = []
    for _ in range(7):
        beats += [e for e in rig.tick(300) if e["sensor_id"] == "s1" and e["event_type"] == "sensor.health"]
    assert rig.probe.polls == polls and len(beats) == 7 and {b["metadata"]["state"] for b in beats} == {"disabled"}
    assert rig.probe.health.state == "stopped"


def test_enabling_starts_it_again():
    rig = Rig()
    rig.push({"adapters": {"s1": {"enabled": False}}})
    sent = rig.push({"adapters": {"s1": {"enabled": True}}}, seq=2)
    assert results(sent) == [(2, "applied", None)]
    health = [e["metadata"] for e in sent if e["sensor_id"] == "s1" and e["event_type"] == "sensor.health"]
    assert health[0]["state"] == "ok" and health[0]["started"] is True
    before = rig.probe.polls
    rig.tick()
    assert rig.probe.polls == before + 1 and rig.probe.starts == 2


@pytest.mark.parametrize("raw, why", [
    (wire({"adapters": {"s1": {"enabled": False}}}, key=b"z" * 40), "bad_signature"),
    (wire({"adapters": {"s1": {"enabled": False}}}, node="other"), "wrong_node"),
    (b"{}", "bad_format"),
])
def test_commands_that_are_not_genuine_change_nothing_and_get_no_answer(raw, why):
    rig = Rig()
    sent = rig.tick(raw=raw)
    assert results(sent) == [] and rig.node.disabled == set() and rig.state.last_seq == 0
    assert rig.node.remote_refused == {why: 1}


def test_an_old_command_cannot_be_replayed_and_a_repeat_gets_the_same_answer():
    rig = Rig()
    rig.push({"adapters": {"s1": {"enabled": False}}}, seq=10)
    assert results(rig.push({"adapters": {"s1": {"enabled": True}}}, seq=9)) == []  # older: ignored
    assert rig.node.disabled == {"s1"}
    rig.push({"adapters": {"s1": {"enabled": True}}}, seq=10)  # core asking again for seq 10
    assert rig.node.disabled == {"s1"} and rig.node.remote_refused == {"replay": 1}  # not applied again, not a replay
    assert rig.state.last_seq == 10 and rig.state.last_result == "applied"


def test_an_expired_command_is_refused_but_answered():
    rig = Rig()
    sent = rig.tick(1000, raw=wire({"adapters": {"s1": {"enabled": False}}}, expires=at(500)))
    assert results(sent) == [(1, "rejected", "expired")] and rig.node.disabled == set()


def test_a_command_is_applied_all_or_not_at_all():
    rig = Rig()
    sent = rig.push({"adapters": {"s1": {"enabled": False}, "ghost": {"enabled": True}}})
    assert results(sent) == [(1, "rejected", "invalid_setting")] and rig.node.disabled == set()
    sent = rig.push({"adapters": {"s1": {"enabled": False}}, "zones": {"s1": [{"name": "a", "polygon": SQUARE}]}},
                    seq=2)
    assert results(sent) == [(2, "rejected", "unsupported")] and rig.node.disabled == set()  # probe has no zones


def test_a_zone_cannot_reuse_the_name_of_a_masked_one():
    rig = Rig(masked=("hidden",))
    sent = rig.push({"zones": {"cam": [{"name": "hidden", "polygon": SQUARE}]}})
    assert results(sent) == [(1, "rejected", "invalid_setting")]


def test_nothing_that_loosens_privacy_can_be_pushed():
    rig = Rig(masked=("hidden",))
    attempts = [{"masked_zones": []}, {"profile": "lab"}, {"adapters": {"s1": {"profile": "lab"}}}]
    for i, settings in enumerate(attempts, 1):
        assert results(rig.push(settings, seq=i)) == [(i, "rejected", "invalid_setting")]
    policy = rig.node.privacy.policy
    assert policy.masked_zones == frozenset({"hidden"}) and policy.profile == "production"


def test_new_zones_replace_the_old_and_are_reported_at_once():
    rig = Rig()
    rig.tick()
    sent = rig.push({"zones": {"cam": [{"name": "garden", "polygon": SQUARE}]}})
    zones = {e["zone"]: e["metadata"]["polygon"] for e in sent if e["event_type"] == "sensor.zones"}
    assert zones == {"garden": [0.1, 0.1, 0.9, 0.1, 0.9, 0.9, 0.1, 0.9]}  # driveway and walkway are gone


def test_a_node_with_no_key_takes_nothing():
    rig = Rig(remote=False)
    assert results(rig.tick(raw=wire({"adapters": {"s1": {"enabled": False}}}))) == [] and rig.node.disabled == set()


def test_settings_survive_a_restart_and_a_damaged_file_is_ignored(tmp_path):
    path = str(tmp_path / "remote.json")
    rig = Rig(path)
    rig.push({"adapters": {"s1": {"enabled": False}}, "zones": {"cam": [{"name": "garden", "polygon": SQUARE}]}}, seq=5)
    assert (tmp_path / "remote.json").stat().st_mode & 0o777 == 0o600
    again = Rig(path)  # a restarted node
    assert again.node.disabled == {"s1"} and again.probe.starts == 0  # switched off before it could start
    assert [n for n, _ in again.cam.describe_zones()] == ["garden"] and again.state.last_seq == 5
    (tmp_path / "remote.json").write_text('{"adapters": {"s1": {"enabled": false}}, "zones": 7, "last_seq": "x"')
    assert Rig(path).node.disabled == {"s1"}  # nobody knows what was off: what is not simulated is (ADR-0031)
    (tmp_path / "remote.json").write_text(json.dumps({"last_seq": 3, "adapters": {"bad id!": False}}))
    fresh = Rig(path)
    assert fresh.node.disabled == set() and fresh.state.last_seq == 3  # bad entries dropped, replay guard kept


# -- core -------------------------------------------------------------------
def test_core_queues_signs_and_republishes_until_answered_or_expired():
    core, sent = CoreService(), []
    core.ingest(json.dumps(Rig().tick()[0]), T0)  # any event makes node "n" known
    assert core.node_known("n") and not core.node_known("other")
    seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, T0, "ann")
    assert core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, T0, "ann") == seq + 1  # rises
    assert core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, T0 - timedelta(days=9), "ann") > seq + 1
    with pytest.raises(ValueError):
        core.queue_command("n", {"profile": "lab"}, T0, "ann")
    class Keys:
        def __truediv__(self, name):
            return KeyFile(KEY.decode() if name == "n.key" else None)

    publish = lambda topic, payload: sent.append((topic, payload))  # noqa: E731
    # the two others wait, also the one queued while the clock was nine days back
    assert publish_commands(core, Keys(), publish, T0) == 1 and {t for t, _ in sent} == {"signalweave/v1/n/commands"}
    assert open_command(KEY, sent[0][1], "n")[1] == "ok"
    assert publish_commands(core, Keys(), publish, T0 + timedelta(seconds=10)) == 0   # not again so soon
    assert publish_commands(core, Keys(), publish, T0 + timedelta(seconds=31)) == 1   # until it is answered
    core.due_commands(T0 + timedelta(hours=4))
    assert {c["state"] for c in core.commands()} == {"expired"}
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("node.command.queued") == 3 and kinds.count("node.command.result") == 3 and core.verify_audit()


def test_a_node_without_a_key_file_cannot_be_commanded():
    core = CoreService()
    core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, T0, "ann")
    assert publish_commands(core, None, lambda *_: None, T0) == 0
    assert [(c["state"], c["reason"]) for c in core.commands()] == [("rejected", "no_key")]


def test_the_whole_round_trip_from_queue_to_applied():
    core, rig = CoreService(), Rig()
    transport = rig.t
    for e in rig.tick():
        core.ingest(json.dumps(e), at(rig.clock), source_node="n")
    seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, at(rig.clock), "ann")

    class Keys:
        def __truediv__(self, _name):
            return KeyFile(KEY.decode())

    publish_commands(core, Keys(), lambda _t, p: transport.commands.append(p), at(rig.clock))
    for e in rig.tick():
        assert core.ingest(json.dumps(e), at(rig.clock), source_node="n") in ("accepted", "duplicate")
    assert [(c["seq"], c["state"]) for c in core.commands()] == [(seq, "applied")]
    for _ in range(5):  # heartbeats go on, so a switched-off sensor is not reported as silent
        for e in rig.tick(300):
            core.ingest(json.dumps(e), at(rig.clock), source_node="n")
    status = core.sensor_status(at(rig.clock + 60))["n-s1" if "n-s1" in core.sensor_status(at(rig.clock)) else "s1"]
    assert status["reported_state"] == "disabled" and status["stale"] is False
    assert all("supervisor" not in k for k in core.sensor_status(at(rig.clock)))  # replies are not a sensor


def test_only_the_commanded_node_can_answer_its_command():
    core = CoreService()
    seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, T0, "ann")
    other = Rig()
    reply = other.node._command_result(T0, seq, "applied", None).to_dict()
    reply["node_id"] = "elsewhere"
    assert core.ingest(json.dumps(reply), T0, source_node="elsewhere") == "accepted"
    assert core.commands()[0]["state"] == "pending"  # that answer was about another node's command


# -- the API ----------------------------------------------------------------
def test_only_an_admin_can_push_and_only_known_nodes_and_sensors(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, pw, role)
    core, now = CoreService(db), datetime.now(timezone.utc)
    rig = Rig()
    for e in rig.tick():
        e["timestamp"] = format_ts(now)
        core.ingest(json.dumps(e), now)
    core.close()
    app = create_app(db, auth, secure_cookie=False)

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": pw}, headers={"x-signalweave": "1"})
        return c

    h, body = {"x-signalweave": "1"}, {"adapters": {"s1": {"enabled": False}}}
    assert client("viewer").post("/api/nodes/n/settings", json=body, headers=h).status_code == 403
    assert client("operator").post("/api/nodes/n/settings", json=body, headers=h).status_code == 403
    admin = client("admin")
    assert admin.post("/api/nodes/n/settings", json=body).status_code == 403           # needs the header
    assert admin.post("/api/nodes/nope/settings", json=body, headers=h).status_code == 404
    assert admin.post("/api/nodes/n/settings", json={"adapters": {"ghost": {"enabled": True}}},
                      headers=h).status_code == 422
    for bad in ({"profile": "lab"}, {"adapters": {"s1": {"enabled": True, "source": "x"}}}, {}):
        assert admin.post("/api/nodes/n/settings", json=bad, headers=h).status_code == 422
    done = admin.post("/api/nodes/n/settings", json=body, headers=h)
    assert done.status_code == 200 and done.json()["state"] == "pending"
    listed = client("operator").get("/api/commands").json()
    assert [(c["actor"], c["state"]) for c in listed] == [("admin", "pending")]
    assert 0 <= listed[0]["waiting_s"] < 60  # the dashboard says "no answer" only after two minutes
    assert client("viewer").get("/api/commands").status_code == 403


def test_a_removed_zone_leaves_the_map_at_once(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    AuthStore(auth).set_user("op", pw, "operator")
    core, now = CoreService(db), datetime.now(timezone.utc)
    rig = Rig()
    rig.clock = int((now - T0).total_seconds()) - 60
    for e in rig.tick(10):  # the first report: driveway and walkway
        core.ingest(json.dumps(e), now)
    replacement = {"zones": {"cam": [{"name": "garden", "polygon": SQUARE}]}}
    for e in rig.push(replacement, expires=now + timedelta(hours=1)):  # then a replacement
        core.ingest(json.dumps(e), now)
    core.close()
    c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    c.post("/api/login", json={"username": "op", "password": pw}, headers={"x-signalweave": "1"})
    assert [z["zone"] for z in c.get("/api/zones").json()] == ["garden"]


# -- findings of the independent review --------------------------------------
def test_replacing_zones_never_uncovers_a_masked_area(tmp_path):
    from signalweave_adapter_vision.camera import CameraAdapter
    from signalweave_adapter_vision.tracker import Track

    secret = {"name": "neighbor_masked", "polygon": [[0, 0], [0.4, 0], [0.4, 1], [0, 1]]}
    path = str(tmp_path / "remote.json")

    def build():
        cam = CameraAdapter("cam", "n", {"source": "x", "zones": [secret, {"name": "driveway", "polygon": SQUARE}]})
        node = EdgeNode("n", [cam], PrivacyFilter(PrivacyPolicy("production", frozenset({"neighbor_masked"})), "n"),
                        Spool(), MemoryTransport(), heartbeat_s=0, command_clock=lambda: at(0),
                        remote=RemoteControl(KEY, RemoteState(path)))
        node.start()
        return cam, node

    cam, node = build()
    everything = {"name": "everything", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}
    node.transport.commands.append(wire({"zones": {"cam": [everything]}}))
    node.tick(at(1))
    assert [z.name for z in cam.tracker.zones] == ["neighbor_masked", "everything"]
    behind_the_fence = Track("vehicle", (0.1, 0.2, 0.3, 0.6), T0, T0)  # its foot is inside the masked area
    assert cam.tracker._zone_of(behind_the_fence) == "neighbor_masked"  # so the edge still drops it
    again, _ = build()  # and after a restart
    assert [z.name for z in again.tracker.zones] == ["neighbor_masked", "everything"]


def test_a_command_that_makes_an_adapter_raise_is_answered_and_the_node_carries_on(tmp_path):
    class Fragile(Probe):
        def start(self):
            super().start()
            if self.starts > 1:
                raise OSError("device busy")

    rig = Rig()
    rig.node.adapters[0] = fragile = Fragile("s1")
    fragile.protected_zones = frozenset()
    rig.node.start()
    rig.push({"adapters": {"s1": {"enabled": False}}})
    sent = rig.push({"adapters": {"s1": {"enabled": True}}}, seq=2)  # start() raises: no crash, and it is answered
    assert results(sent) == [(2, "applied", None)] and rig.state.last_seq == 2
    rig.tick()  # polling goes on, and any fault is reported the usual way
    # a state file that cannot be written does not turn an answer into a crash loop either
    broken = Rig(str(tmp_path / "no" / "such" / "dir" / "remote.json"))
    assert results(broken.push({"adapters": {"s1": {"enabled": False}}})) == [(1, "rejected", "failed")]
    assert broken.state.last_seq == 1 and broken.node.disabled == {"s1"}  # off now, but not said to be so for good


def test_an_adapter_that_fails_while_applying_makes_the_command_rejected_not_fatal():
    rig = Rig()
    rig.cam.apply_remote = lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))
    sent = rig.push({"zones": {"cam": [{"name": "garden", "polygon": SQUARE}]}})
    assert results(sent) == [(1, "rejected", "failed")]


def test_expiry_is_judged_by_the_wall_clock_and_distant_expiries_are_refused():
    rig = Rig()
    far = rig.tick(raw=wire({"adapters": {"s1": {"enabled": False}}}, expires=at(48 * 3600)))
    assert results(far) == [(1, "rejected", "expired")] and rig.node.disabled == set()
    t, wall = MemoryTransport(), [at(0)]
    node = EdgeNode("n", [Probe("s1")], PrivacyFilter(PrivacyPolicy(), "n"), Spool(), t,
                    remote=RemoteControl(KEY), command_clock=lambda: wall[0])  # tick clock far behind the wall clock
    node.start()
    wall[0] = at(7200)
    t.commands.append(wire({"adapters": {"s1": {"enabled": False}}}, expires=at(3600)))
    node.tick(at(10))
    assert node.disabled == set()  # the tick clock said 10 s, the wall clock said it was over


def test_a_state_file_with_one_bad_part_keeps_the_good_part(tmp_path):
    path = tmp_path / "remote.json"
    path.write_text(json.dumps({"last_seq": 4, "adapters": {"s1": False}, "zones": {"cam": [{"name": "a"}]}}))
    state = RemoteState(str(path))
    assert state.adapters == {"s1": False} and state.zones == {} and state.last_seq == 4


def test_too_many_waiting_commands_are_refused():
    from signalweave_core.service import TooManyCommands

    core = CoreService()
    for _ in range(5):
        core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, T0, "ann")
    with pytest.raises(TooManyCommands):
        core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, T0, "ann")
    core.queue_command("other", {"adapters": {"s1": {"enabled": True}}}, T0, "ann")  # another node is unaffected
    core.due_commands(T0 + timedelta(hours=2))  # expiry frees the queue: the first two had their hour
    core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, T0 + timedelta(hours=2), "ann")


def test_a_late_answer_corrects_expired_and_a_repeated_answer_is_harmless():
    core, rig = CoreService(), Rig()
    seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, T0, "ann")
    core.due_commands(T0 + timedelta(hours=2))
    assert core.commands()[0]["state"] == "expired"
    reply = json.dumps(rig.node._command_result(T0, seq, "applied", None).to_dict())
    assert core.ingest(reply, T0 + timedelta(hours=2), source_node="n") == "accepted"
    assert core.ingest(reply, T0 + timedelta(hours=2), source_node="n") == "duplicate"  # redelivery
    assert core.commands()[0]["state"] == "applied"
    assert core.verify_audit()


def test_the_audit_log_says_what_was_changed():
    core = CoreService()
    core.queue_command("n", {"adapters": {"cam": {"enabled": False}},
                             "zones": {"cam": [{"name": "garden", "polygon": SQUARE}]}}, T0, "ann")
    detail = next(d for _, k, d in core.audit_log() if k == "node.command.queued")
    assert detail["adapters"] == {"cam": False} and detail["zones"] == {"cam": ["garden"]} and detail["by"] == "ann"


def test_a_switched_off_camera_is_not_counted_as_seeing_cars():
    from signalweave_events import make_event

    core = CoreService()
    now = datetime.now(timezone.utc)
    for etype, meta, when in (("vision.vehicle.entered", {"track_id": "t1"}, now - timedelta(minutes=30)),
                              ("sensor.health", {"state": "disabled"}, now - timedelta(minutes=10))):
        e = make_event(sensor_id="cam", node_id="n", event_type=etype, when=when, adapter="t", metadata=meta)
        assert core.ingest(json.dumps(e.to_dict()), now) == "accepted"
    assert core.vehicles_present(now) == 0  # nobody was watching: the car's departure would not be seen


def test_the_adapters_list_says_enabled_from_what_the_node_reported_and_only_known_node_ids_are_commanded(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    AuthStore(auth).set_user("admin", pw, "admin")
    core, now = CoreService(db), datetime.now(timezone.utc)
    rig = Rig()
    rig.clock = int((now - T0).total_seconds())
    for e in rig.push({"adapters": {"s1": {"enabled": False}}}, expires=now + timedelta(hours=1)):
        core.ingest(json.dumps(e), now)
    for _ in range(5):
        core.queue_command("n", {"adapters": {"s1": {"enabled": True}}}, now, "ann", ttl_s=600)
    core.close()
    c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    c.post("/api/login", json={"username": "admin", "password": pw}, headers={"x-signalweave": "1"})
    listed = {a["sensor_id"]: a for a in c.get("/api/adapters").json()}
    assert listed["s1"]["enabled"] is False and listed["s1"]["state"] == "disabled"
    assert listed["cam"]["enabled"] is True
    h = {"x-signalweave": "1"}
    over = c.post("/api/nodes/n/settings", json={"adapters": {"s1": {"enabled": True}}}, headers=h)
    assert over.status_code == 429
    odd = c.post("/api/nodes/Node.A/settings", json={"adapters": {"s1": {"enabled": True}}}, headers=h)
    assert odd.status_code == 404


class Failing(Probe):
    def __init__(self, sid, on):
        super().__init__(sid)
        self.on, self.stops = on, 0

    def start(self):
        if self.on == "start":
            raise OSError("device busy")
        super().start()

    def stop(self):
        self.stops += 1
        if self.on == "stop":
            raise OSError(30, "Read-only file system")
        super().stop()


def _node(*adapters):
    return EdgeNode("n", list(adapters), PrivacyFilter(PrivacyPolicy(), "n"), Spool(), MemoryTransport())


def test_an_adapter_that_cannot_start_does_not_keep_the_others_from_starting():
    bad, good = Failing("bad", "start"), Probe("good")
    node = _node(bad, good)
    node.start()
    node.tick(at(1))
    assert good.starts == 1 and good.polls == 1 and bad.polls == 1  # still polled, so a fault is reported


def test_an_adapter_that_cannot_stop_does_not_keep_the_others_from_stopping():
    bad, good = Failing("bad", "stop"), Probe("good")
    node = _node(bad, good)
    node.start()
    settled = []
    node._settle = lambda: settled.append(1)
    node.stop(at(1))
    assert bad.stops == 1 and good.health.state == "stopped" and settled == [1]
