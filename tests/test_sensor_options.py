"""Prepared settings of a sensor, chosen by name in the dashboard (ADR-0031): the node, the core and the API. The "real"
sensors here are stand-ins made by the test: nothing opens a device."""
import json
import logging
import os
import tomllib
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService, cameras
from signalweave_core import mqtt_ingest as mi
from signalweave_core.attention import Attention
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool, config, firstrun
from signalweave_edge import options as opt
from signalweave_edge.remote import KEEP_DONE, RemoteControl, RemoteState
from signalweave_events import format_ts, parse_ts
from signalweave_events.commands import MIN_KEY_LENGTH, open_command, sign, validate_settings
from signalweave_sdk import Capabilities, SensorAdapter

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
KEY = b"k" * 40
SECRET = "rtsp://ann:hunter2@10.9.8.7/stream"
SQUARE = [[0.1, 0.1], [0.4, 0.1], [0.4, 0.4], [0.1, 0.4]]
OTHER = [[0.5, 0.5], [0.9, 0.5], [0.9, 0.9]]
BASE = """
[node]
id = "porch"
[privacy]
masked_zones = ["neighbour"]
[[adapter]]
type = "sim-vision"
id = "cam"
masks = [{ name = "door", polygon = [[0, 0], [0.2, 0], [0.2, 0.2]] }]
[[adapter]]
type = "sim-gps"
id = "gps"
[[adapter]]
type = "sim-weather"
id = "wx"
"""
OPTIONS = f"""
[[option]]
sensor = "cam"
name = "front"
type = "camera"
source = "{SECRET}"
masks = [{{ name = "window", polygon = [[0.7, 0.7], [0.9, 0.7], [0.9, 0.9]] }}]
zones = [{{ name = "path", polygon = [[0, 0], [1, 0], [1, 1]] }},
  {{ name = "neighbour", polygon = [[0, 0], [0.5, 0], [0.5, 1]] }}]
[[option]]
sensor = "cam"
name = "back"
type = "camera"
source = 1
[[option]]
sensor = "gps"
name = "gpsd"
type = "gpsd"
host = "10.9.8.7"
[[option]]
sensor = "wx"
name = "absent"
"""


class Real(SensorAdapter):
    """A real sensor that notes what happens to it."""
    adapter_name, synthetic, made = "stand-in", False, []
    remote_settings = frozenset({"zones"})

    def __init__(self, *a):
        super().__init__(*a)
        self.polls = self.starts = self.stops = 0
        self.zones = [(z["name"], z["polygon"]) for z in self.config.get("zones", [])]
        self.fails = False
        Real.made.append(self)

    def capabilities(self):
        return Capabilities(("vision.motion.detected",), 1.0)

    def check_remote(self, key, value):
        pass

    def apply_remote(self, key, value):
        self.zones = [z for z in self.zones if z[0] in self.protected_zones] + [
            (z["name"], z["polygon"]) for z in value]

    def describe_zones(self):
        return [(name, [v for p in polygon for v in p]) for name, polygon in self.zones]

    def start(self):
        self.starts += 1
        super().start()

    def stop(self):
        self.stops += 1
        super().stop()

    def poll(self, now):
        self.polls += 1
        if self.fails:
            raise ConnectionError("no device")
        return []


@pytest.fixture(autouse=True)
def stand_ins(monkeypatch):
    real = config._registry()
    Real.made = []
    monkeypatch.setattr(config, "_registry", lambda: {**real, "camera": Real, "gpsd": Real})


class Rig:
    """A node as main.py makes it, from the text of edge.toml, with its state in `path`. `prior`: so many runs with what
    is on trial have ended uncleanly."""

    def __init__(self, path, text=BASE + OPTIONS, prior=0, remote=True, guard=None, clock=0):
        self.path, self.mono, self.clock = path, 0.0, clock
        (path / "edge.toml").write_text(text)
        if prior:
            for choice in (state := self.saved).get("options", {}).values():
                choice["runs"] = prior
            (path / "remote.json").write_text(json.dumps(state))
        cfg = config.load(str(path / "edge.toml"), {})
        rc = RemoteControl(KEY, RemoteState(str(path / "remote.json"))) if remote else None
        options, adapters = opt.sensors_and_options(cfg, monotonic=lambda: self.mono)
        self.t = MemoryTransport()
        self.node = EdgeNode("porch", adapters, PrivacyFilter(PrivacyPolicy(
            cfg.profile, frozenset(cfg.masked_zones)), "porch"), Spool(), self.t, heartbeat_s=300, remote=rc,
            command_clock=lambda: self.now, options=options, guard=guard)
        self.node.start()

    @property
    def now(self):
        return T0 + timedelta(seconds=self.clock)

    def tick(self, seconds=10, **settings):
        self.clock += seconds
        self.mono += seconds
        if drawn := {**settings.get("zones", {}), **settings.get("lines", {})}:  # as core does
            settings.setdefault("zones_for", {s: self.node.remote.state.running(s) for s in drawn})
        if settings:
            seq = self.node.remote.state.last_seq + 1
            self.t.commands.append(sign(KEY, {"v": 1, "id": "c" * 32, "node": "porch", "seq": seq, "set": settings,
                                              "expires": format_ts(self.now + timedelta(hours=1))}))
        before = len(self.t.log)
        self.node.tick(self.now)
        return [json.loads(p) for _, p in self.t.log[before:]]

    def choose(self, sensor, name):
        kind = {**opt.KINDS, None: ""}
        offered = self.node.options.choices(f"porch-{sensor}").get(name) if self.node.options else None
        real = {"real": [f"porch-{sensor}"]} if offered and offered.adapter in kind and not offered.synthetic else {}
        out = self.tick(options={f"porch-{sensor}": name}, **real)
        answer = next(e for e in out if e["event_type"] == "node.command")["metadata"]
        return answer["result"], answer.get("reason"), out

    def sensor(self, sensor):
        return next((a for a in self.node.adapters if a.sensor_id == f"porch-{sensor}"), None)

    @property
    def saved(self):
        return json.loads((self.path / "remote.json").read_text())


def offered(events, sensor="cam"):
    return {e["metadata"]["option"]: e["metadata"] for e in events
            if e["event_type"] == "sensor.option" and e["sensor_id"] == f"porch-{sensor}"}


def running(events, sensor="cam"):
    return next(name for name, o in offered(events, sensor).items() if o["chosen"])


# -- nothing changes without options ------------------------------------------------------------------
def shape(events):
    return [(e["event_type"], e["sensor_id"], e.get("zone"), e["metadata"].get("state")) for e in events]


def test_a_node_without_options_says_and_saves_what_it_always_did(tmp_path):
    rig = Rig(tmp_path, BASE)
    assert rig.node.options is None
    first = rig.tick()
    assert first and not offered(first) and not any(e["event_type"] == "sensor.option" for e in first)
    rig.tick(adapters={"porch-gps": {"enabled": False}})
    assert set(rig.saved) == {"last_seq", "last_result", "last_reason", "adapters", "zones"}
    assert rig.choose("cam", "front")[:2] == ("rejected", "invalid_setting")
    assert rig.choose("cam", "installed")[:2] == ("rejected", "invalid_setting")


def test_options_without_a_command_key_are_not_even_reported(tmp_path):
    rig = Rig(tmp_path, remote=False)
    assert rig.node.options is None and not offered(rig.tick())
    assert shape(Rig(tmp_path, BASE, remote=False).tick()) == shape(Rig(tmp_path, remote=False).tick())


# -- only names ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", [
    SECRET, "10.9.8.7", "/dev/video0", "../x", "usb camera", "Front", "aa:bb:cc:dd:ee:ff", "", "x" * 80, None, 1, True,
    ["front"], {"source": 0}, {"name": "front", "masks": []}, 433.92])
def test_a_choice_is_a_name_and_nothing_else_in_core_and_node(name, tmp_path):
    settings = {"options": {"porch-cam": name}}
    assert validate_settings(settings)
    rig = Rig(tmp_path)
    before = rig.sensor("cam")
    out = rig.tick(**settings)
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["result"] == "rejected"
    assert rig.sensor("cam") is before and not rig.node.remote.state.options
    core = CoreService(":memory:")
    with pytest.raises(ValueError):
        core.queue_command("porch", settings, T0, "ann")


@pytest.mark.parametrize("settings", [
    {"options": {}}, {"options": []}, {"options": {"Porch cam": "front"}},
    {"options": {f"s{i}": "front" for i in range(17)}},
    {"options": {"porch-cam": "front"}, "zones": {"porch-cam": [{"name": "a", "polygon": SQUARE}]}},
    {"options": {"porch-cam": "front"}, "adapters": {"porch-cam": {"enabled": True}}},
    {"options": {"porch-cam": "front"}, "masks": {}}, {"options": {"porch-cam": "front"}, "password": "x"}])
def test_what_else_a_choice_may_not_carry(settings):
    assert validate_settings(settings)


def test_core_never_signs_a_row_that_does_not_pass_the_check(tmp_path):
    core = CoreService(":memory:")
    seq = core.queue_command("porch", {"options": {"porch-cam": "front"}}, T0, "ann")
    core.db.execute("UPDATE node_commands SET settings=? WHERE seq=?",
                    (json.dumps({"options": {"porch-cam": SECRET}}), seq))
    (tmp_path / "porch.key").write_bytes(KEY)
    sent = []
    mi.publish_commands(core, tmp_path, lambda t, p: sent.append(p), T0 + timedelta(seconds=1))
    assert not sent and core.commands()[0]["reason"] == "invalid_setting"
    settings = {"options": {"porch-cam": "front"}, "real": ["porch-cam"]}
    core.queue_command("porch", settings, T0, "ann")
    mi.publish_commands(core, tmp_path, lambda t, p: sent.append(p), T0 + timedelta(seconds=2))
    assert open_command(KEY, sent[0], "porch")[0]["set"] == settings


def test_no_setting_leaves_the_node_in_an_event_a_log_line_or_its_state(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    broken = '\n[[option]]\nsensor = "gps"\nname = "bad"\ntype = "gpsd"\nport = "hunter2"\n'
    rig = Rig(tmp_path, BASE + OPTIONS + broken)
    out = rig.tick()
    out += rig.choose("cam", "front")[2]
    rig.sensor("cam").fails = True
    out += rig.tick() + rig.tick(3600) + rig.choose("cam", "back")[2]
    Rig(tmp_path, prior=5).tick()
    text = json.dumps(out) + caplog.text + (tmp_path / "remote.json").read_text()
    assert offered(out)["front"] == {"option": "front", "adapter": "camera", "synthetic": False, "chosen": False,
                                     "fallback": False}
    for setting in ("hunter2", "10.9.8.7", "rtsp", "window", "door"):
        assert setting not in text
    reports = [e for e in out if e["event_type"] == "sensor.option"]
    assert all(set(e["metadata"]) == {"option", "adapter", "synthetic", "chosen", "fallback"} for e in reports)


# -- what can be offered ------------------------------------------------------------------------------
@pytest.mark.parametrize("block", [
    'sensor = "cam"\nname = "x"\ntype = "gpsd"',  # another kind of sensor
    'sensor = "cam"\nname = "x"\ntype = "isolated"\nmanifest = "/x"',
    'sensor = "cam"\nname = "x"\ntype = "presence"',
    'sensor = "cam"\nname = "x"\ntype = ["camera"]',
    'sensor = "cam"\nname = "installed"\ntype = "camera"',
    'sensor = "cam"\nname = "http://x"\ntype = "camera"',
    'sensor = "nosuch"\nname = "x"\ntype = "camera"',
    'sensor = "wx"\nname = "absent"\ntype = "sim-weather"',
    'sensor = "cam"\nname = "x"\ntype = "camera"\nmasks = [{ name = "m", polygon = [[0, 0]] }]',
    'sensor = "cam"\nname = "x"\ntype = "camera"\nmasks = "all"'])
def test_a_block_that_cannot_be_used_is_left_out_and_the_node_starts(block, tmp_path, caplog):
    rig = Rig(tmp_path, BASE + "\n[[option]]\n" + block
              + '\n[[option]]\nsensor = "cam"\nname = "ok"\ntype = "camera"\n')
    assert set(offered(rig.tick())) == ({"installed", "ok"} if 'sensor = "wx"' in block else set())
    assert "nothing can be chosen for" in caplog.text
    assert len(rig.node.adapters) == 3
    with pytest.raises(opt.BadOption):
        opt.SensorOptions(config.load(str(tmp_path / "edge.toml"), {}), strict=True)


@pytest.mark.parametrize("more", ['option = 5', '[option]\nname = "x"'])
def test_options_that_are_no_list_do_not_stop_the_node(more, tmp_path):
    rig = Rig(tmp_path, more + "\n" + BASE if more[0] == "o" else BASE + more)
    assert len(rig.node.adapters) == 3 and not offered(rig.tick())


def test_absent_is_only_for_a_sensor_that_is_installed_as_simulated(tmp_path):
    text = BASE.replace('type = "sim-gps"', 'type = "gpsd"') + '\n[[option]]\nsensor = "gps"\nname = "absent"\n'
    assert not offered(Rig(tmp_path, text).tick(), "gps")


# -- a choice -----------------------------------------------------------------------------------------
def test_a_choice_swaps_one_sensor_and_the_others_go_on(tmp_path):
    rig = Rig(tmp_path)
    assert running(rig.tick()) == "installed"
    old, gps = rig.sensor("cam"), rig.sensor("gps")
    result, _, out = rig.choose("cam", "front")
    new = rig.sensor("cam")
    assert result == "applied" and new is not old and new.starts == 1 and new.polls == 1
    assert rig.sensor("gps") is gps and [
        a.sensor_id for a in rig.node.adapters] == ["porch-cam", "porch-gps", "porch-wx"]
    assert running(out) == "front"
    said = next(e for e in out if e["event_type"] == "sensor.adapter" and e["sensor_id"] == "porch-cam")
    assert said["metadata"]["synthetic"] is False and said["provenance"]["synthetic"] is False
    assert rig.choose("cam", "front")[0] == "applied" and rig.sensor("cam") is new  # the same again changes nothing
    assert rig.choose("cam", "installed")[0] == "applied"
    assert new.stops == 1 and rig.sensor("cam").synthetic and not rig.node.remote.state.options
    assert "options" not in rig.saved


def test_a_choice_that_is_not_offered_changes_nothing_and_neither_do_the_others_with_it(tmp_path):
    rig = Rig(tmp_path)
    cam = rig.sensor("cam")
    out = rig.tick(options={"porch-cam": "front", "porch-gps": "nosuch"})
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["reason"] == "invalid_setting"
    assert rig.sensor("cam") is cam and not rig.node.remote.state.options


def test_a_sensor_that_cannot_be_made_any_more_leaves_the_old_one_running(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    cam = rig.sensor("cam")

    def broken(*a):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(opt, "make_adapter", broken)
    assert rig.choose("cam", "front")[:2] == ("rejected", "failed")
    assert rig.sensor("cam") is cam and rig.tick() is not None and not rig.node.remote.state.options


def test_a_new_sensor_that_does_not_work_does_not_disturb_the_others(tmp_path, monkeypatch):
    def broken(self):
        raise OSError("no device")
    monkeypatch.setattr(Real, "start", broken)
    monkeypatch.setattr(Real, "poll", lambda self, now: broken(self))
    rig = Rig(tmp_path)
    assert rig.choose("cam", "front")[0] == "applied"
    out = rig.tick(301)
    states = {e["sensor_id"]: e["metadata"]["state"] for e in out if e["event_type"] == "sensor.health"}
    assert states["porch-gps"] == "ok" and rig.node.remote.state.options["porch-cam"]["state"] == "trying"


# -- masks, maintenance, off and consent --------------------------------------------------------------
@pytest.mark.parametrize("name", ["front", "back"])
def test_every_mask_of_the_sensor_stays_whatever_is_chosen(name, tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", name)
    cam = rig.sensor("cam")
    assert {m["name"] for m in cam.config["masks"]} == {"door", "window"}
    assert cam.config["zones"][0]["name"] == "neighbour" and cam.protected_zones == {"neighbour"}
    rig.tick(zones={"porch-cam": [{"name": "drive", "polygon": SQUARE}]})
    assert [z[0] for z in rig.sensor("cam").zones] == ["neighbour", "drive"]  # a push cannot take it away either
    out = rig.tick(zones={"porch-cam": [{"name": "neighbour", "polygon": SQUARE}]})
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["result"] == "rejected"


def test_an_installed_real_camera_has_the_masks_of_its_options_too(tmp_path):
    text = (BASE + OPTIONS).replace('type = "sim-vision"', 'type = "camera"\nsource = 0')
    rig = Rig(tmp_path, text)
    assert {m["name"] for m in rig.sensor("cam").config["masks"]} == {"door", "window"}
    rig.choose("cam", "back")
    rig.choose("cam", "installed")
    cam = rig.sensor("cam")
    assert {m["name"] for m in cam.config["masks"]} == {"door", "window"} and cam.config["source"] == 0


def test_if_the_installed_masks_cannot_be_read_nothing_can_be_chosen(tmp_path):
    text = (BASE + OPTIONS).replace("[0.2, 0], [0.2, 0.2]", "[7, 0], [0.2, 0.2]")
    assert not offered(Rig(tmp_path, text).tick())


@pytest.mark.parametrize("name", ["front", "installed"])
def test_a_sensor_that_is_off_stays_off(name, tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "back")
    rig.tick(adapters={"porch-cam": {"enabled": False}})
    result, _, out = rig.choose("cam", name)
    cam = rig.sensor("cam")
    assert result == "applied" and running(out) == name
    states = [e["metadata"]["state"] for e in out
              if e["event_type"] == "sensor.health" and e["sensor_id"] == "porch-cam"]
    assert states == ["disabled"]
    if name == "front":
        assert cam.starts == cam.polls == 0
        again = Rig(tmp_path)  # nor after a restart
        again.tick()
        assert again.sensor("cam").config["source"] == SECRET and again.sensor("cam").starts == 0
        assert again.sensor("cam").polls == 0
        again.tick(adapters={"porch-cam": {"enabled": True}})
        assert again.sensor("cam").starts == 1


def test_a_sensor_that_is_absent_can_be_switched_off_and_stays_off_when_it_returns(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    result, _, out = rig.choose("wx", "absent")
    assert result == "applied" and rig.sensor("wx") is None and running(out, "wx") == "absent"
    assert [e["metadata"]["state"] for e in out if e["sensor_id"] == "porch-wx" and e["event_type"] == "sensor.health"
            ] == ["disabled"]
    assert running(rig.tick(3601), "wx") == "absent"  # said again each hour, or nobody could undo it
    out = rig.tick(adapters={"porch-wx": {"enabled": False}})  # what the end of a consent sends
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["result"] == "applied"
    again = Rig(tmp_path)
    assert again.sensor("wx") is None and "porch-wx" in again.node.disabled
    again.choose("wx", "installed")
    assert again.sensor("wx") is not None and "porch-wx" in again.node.disabled


def test_a_choice_does_not_end_a_maintenance_and_an_absent_sensor_is_no_fault(tmp_path):
    core = CoreService(":memory:")
    rig = Rig(tmp_path)

    def deliver(events, at):
        for e in events:
            assert core.ingest(json.dumps(e), at) in ("accepted", "duplicate")
    deliver(rig.tick(), rig.now)
    Attention(core).maintain("porch", "porch-cam", 240, rig.now, "ann")
    before = core.db.execute("SELECT * FROM attention_maintenance").fetchall()
    deliver(rig.choose("cam", "front")[2], rig.now)
    deliver(rig.choose("wx", "absent")[2], rig.now)
    assert before and core.db.execute("SELECT * FROM attention_maintenance").fetchall() == before
    for _ in range(8):
        deliver(rig.tick(600), rig.now)
    report = json.dumps(Attention(core).report(rig.now)["nodes"])
    assert "porch-wx" not in report


# -- the terminal wins --------------------------------------------------------------------------------
@pytest.mark.parametrize("old, new", [
    ("source = 1", "source = 2"), ('name = "door"', 'name = "gate"'), ('name = "back"', 'name = "yard"'),
    (OPTIONS, "")])
def test_an_edit_on_the_node_ends_the_choice(old, new, tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "back")
    rig.tick(zones={"porch-cam": [{"name": "drive", "polygon": SQUARE}]})
    assert Rig(tmp_path).sensor("cam").config.get("source") == 1  # it is kept over a restart
    text = BASE + OPTIONS
    assert old in text
    later = Rig(tmp_path, text.replace(old, new))
    assert later.sensor("cam").synthetic and "options" not in later.saved and "option_zones" not in later.saved
    assert Rig(tmp_path).sensor("cam").synthetic  # and does not return when the edit is taken back


def test_using_the_installed_type_again_at_the_terminal_ends_the_choice_too(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "back")
    for _ in range(2):
        firstrun.use(tmp_path / "edge.toml", "cam", "sim-vision", {})
        text = (tmp_path / "edge.toml").read_text()
        later = Rig(tmp_path, text)
        assert later.sensor("cam").synthetic and not later.node.remote.state.options
        assert later.choose("cam", "back")[0] == "applied"


def test_zones_belong_to_the_choice_that_they_were_drawn_for(tmp_path):
    rig = Rig(tmp_path)
    rig.tick(zones={"porch-cam": [{"name": "lawn", "polygon": SQUARE}]})
    rig.choose("cam", "back")
    assert "lawn" not in [z[0] for z in rig.sensor("cam").describe_zones()]
    rig.tick(zones={"porch-cam": [{"name": "drive", "polygon": OTHER}]})
    assert [z["name"] for z in rig.saved["zones"]["porch-cam"]] == ["lawn"]  # an older version applies these
    rig = Rig(tmp_path)
    assert "drive" in [z[0] for z in rig.sensor("cam").zones]
    rig.choose("cam", "installed")
    assert "lawn" in [z[0] for z in rig.sensor("cam").describe_zones()]
    rig.choose("cam", "back")
    assert "drive" in [z[0] for z in rig.sensor("cam").zones]


GATE = {"name": "gate", "points": [[0.1, 0.5], [0.9, 0.5]]}


def lines_of(rig):
    return [name for name, _ in rig.sensor("cam").describe_lines()]


@pytest.fixture
def with_lines(monkeypatch):
    """The stand-in for a camera takes lines too."""
    zones = Real.apply_remote
    monkeypatch.setattr(Real, "remote_settings", frozenset({"zones", "lines"}))
    monkeypatch.setattr(Real, "describe_lines", lambda self: [
        (x["name"], [v for p in x["points"] for v in p]) for x in getattr(self, "lines", [])])
    monkeypatch.setattr(Real, "apply_remote", lambda self, key, value: setattr(self, "lines", value)
                        if key == "lines" else zones(self, key, value))


def test_lines_belong_to_the_choice_that_they_were_drawn_for(tmp_path, with_lines):
    rig = Rig(tmp_path)
    rig.tick(lines={"porch-cam": [GATE]})
    rig.choose("cam", "back")
    assert lines_of(rig) == []
    rig.tick(lines={"porch-cam": [{**GATE, "name": "fence"}]})
    assert lines_of(rig) == ["fence"] and [x["name"] for x in rig.saved["lines"]["porch-cam"]] == ["gate"]
    rig = Rig(tmp_path)
    assert lines_of(rig) == ["fence"]
    rig.choose("cam", "installed")
    assert lines_of(rig) == ["gate"]
    rig.choose("cam", "back")
    assert lines_of(rig) == ["fence"]
    refused = rig.tick(lines={"porch-cam": []}, zones_for={"porch-cam": "installed"})  # drawn for another view
    assert next(e for e in refused if e["event_type"] == "node.command")["metadata"]["reason"] == "invalid_setting"
    assert lines_of(rig) == ["fence"]


def test_lines_that_come_with_a_choice_of_another_sensor_survive_a_power_cut(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    monkeypatch.setattr(rig.sensor("gps"), "stop", lambda: (_ for _ in ()).throw(PowerCut()))
    with pytest.raises(PowerCut):
        rig.tick(options={"porch-gps": "gpsd"}, real=["porch-gps"], lines={"porch-cam": [GATE]})
    assert lines_of(Rig(tmp_path)) == ["gate"]


# -- a crash loop, and power loss ---------------------------------------------------------------------
def test_a_crash_loop_after_a_choice_ends_with_what_was_installed(tmp_path):
    Rig(tmp_path).choose("cam", "front")
    for prior in range(opt.FALLBACK_STARTS):
        assert Rig(tmp_path, prior=prior).sensor("cam").config["source"] == SECRET
    rig = Rig(tmp_path, prior=opt.FALLBACK_STARTS)
    out = rig.tick()
    assert rig.sensor("cam").synthetic and running(out) == "installed" and offered(out)["front"]["fallback"]
    assert not offered(out)["back"]["fallback"]
    assert Rig(tmp_path).sensor("cam").synthetic  # also once the node is steady again
    assert rig.choose("cam", "front")[0] == "applied"  # a person may try again
    assert rig.sensor("cam").config["source"] == SECRET and rig.saved["options"]["porch-cam"]["state"] == "trying"


def test_choosing_what_is_installed_clears_the_note_of_a_fallback(tmp_path):
    Rig(tmp_path).choose("cam", "front")
    rig = Rig(tmp_path, prior=9)
    cam = rig.sensor("cam")
    out = rig.choose("cam", "installed")[2]
    assert not any(o["fallback"] for o in offered(out).values()) and rig.sensor("cam") is cam


def test_a_choice_that_worked_for_five_minutes_is_kept_through_later_crashes(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")
    rig.tick(200)
    rig.sensor("cam").fails = True
    rig.tick(50)
    rig.sensor("cam").fails = False
    for _ in range(7):
        rig.tick(30)
    assert rig.saved["options"]["porch-cam"]["state"] == "trying"  # a failure starts the count again
    for _ in range(9):
        rig.tick(60)
    assert rig.saved["options"]["porch-cam"]["state"] == "kept"
    assert Rig(tmp_path, prior=9).sensor("cam").config["source"] == SECRET


def test_a_sensor_that_is_off_is_not_taken_for_one_that_works(tmp_path):
    rig = Rig(tmp_path)
    rig.tick(adapters={"porch-cam": {"enabled": False}})
    rig.choose("cam", "front")
    rig.tick(1000)
    rig.tick(1000)
    assert rig.saved["options"]["porch-cam"]["state"] == "trying"


class PowerCut(BaseException):
    pass


@pytest.mark.parametrize("step", ["before_write", "before_replace", "after_replace", "stop", "start"])
def test_power_loss_at_any_step_leaves_a_node_that_starts(step, tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.choose("gps", "gpsd")
    old = rig.sensor("cam")
    replace = os.replace

    def cut(*a, **k):
        raise PowerCut
    with monkeypatch.context() as m:
        if step == "before_write":
            m.setattr("signalweave_edge.remote.tempfile.mkstemp", cut)
        elif step == "before_replace":
            m.setattr("signalweave_edge.remote.os.replace", cut)
        elif step == "after_replace":
            m.setattr("signalweave_edge.remote.os.replace", lambda *a: (replace(*a), cut()))
        elif step == "stop":
            m.setattr(old, "stop", cut)
        else:
            m.setattr(Real, "start", cut)
        with pytest.raises(PowerCut):
            rig.choose("cam", "front")
    again = Rig(tmp_path, prior=1)
    new = step not in ("before_write", "before_replace")
    assert again.sensor("cam").synthetic is not new
    assert again.node.remote.state.last_seq == (2 if new else 1)  # and core's question gets the right answer
    assert len(again.tick()) and again.sensor("gps").synthetic is False
    assert again.choose("cam", "back")[0] == "applied"


def test_a_choice_that_cannot_be_saved_is_refused_and_nothing_changes(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    cam = rig.sensor("cam")
    with monkeypatch.context() as m:
        def full(*a, **k):
            raise OSError(28, "No space left")
        m.setattr("signalweave_edge.remote.tempfile.mkstemp", full)
        assert rig.choose("cam", "front")[:2] == ("rejected", "failed")
    assert rig.sensor("cam") is cam and not rig.node.remote.state.options
    assert rig.choose("cam", "front")[0] == "applied"


@pytest.mark.parametrize("saved", [
    {"option_zones": {"porch-cam": {"front": 5}}}, {"option_zones": {"porch-cam": 5}},
    {"options": 5}, {"options": {"porch-cam": "front"}}, {"option_zones": [1]},
    {"options": {"porch-cam": {"name": SECRET, "digest": "a" * 64, "state": "kept"}}},
    {"options": {"porch-cam": {"name": "front", "digest": "a" * 64, "state": "kept"}}},
    {"options": {"porch-cam": {"name": "front", "digest": None, "state": "kept"}}},
    {"option_zones": {"porch-cam": {"front": {"digest": "b" * 64, "zones": [{"name": "x"}]}}}}])
def test_a_state_file_that_was_edited_or_damaged_chooses_nothing(saved, tmp_path):
    (tmp_path / "remote.json").write_text(json.dumps({"last_seq": 4, "last_result": "applied", "last_reason": None,
                                                      "adapters": {}, "zones": {}, **saved}))
    rig = Rig(tmp_path)
    assert rig.sensor("cam").synthetic and rig.node.remote.state.last_seq == 4 and len(rig.tick())


# -- old and new versions -----------------------------------------------------------------------------
def test_core_takes_a_list_for_current_only_while_the_node_still_sends_one(tmp_path):
    core = CoreService(":memory:")
    rig = Rig(tmp_path)
    for e in rig.tick() + rig.choose("cam", "front")[2]:
        core.ingest(json.dumps(e), rig.now)
    assert [(o["option"], o["chosen"]) for o in core.sensor_options()["porch", "porch-cam"]] == [
        ("back", False), ("front", True), ("installed", False)]
    # a version from before the options, or one where they were taken out, describes its sensors and nothing more
    late = Rig(tmp_path, BASE)
    late.clock = rig.clock + 60
    for e in late.tick():
        assert core.ingest(json.dumps(e), late.now) in ("accepted", "duplicate")
    assert core.sensor_options() == {}


def test_a_state_with_a_choice_is_one_that_an_older_version_reads(tmp_path):
    rig = Rig(tmp_path)
    rig.tick(zones={"porch-cam": [{"name": "lawn", "polygon": SQUARE}]}, adapters={"porch-gps": {"enabled": False}})
    rig.choose("cam", "front")
    saved = rig.saved  # what it looks at: these keys, with the check it had then
    assert {k: saved[k] for k in ("adapters", "zones")} == {
        "adapters": {"porch-gps": {"enabled": False}} if isinstance(saved["adapters"]["porch-gps"], dict)
        else {"porch-gps": False}, "zones": {"porch-cam": [{"name": "lawn", "polygon": SQUARE}]}}


def test_an_unknown_part_of_a_command_is_refused_as_older_nodes_do(tmp_path):
    rig = Rig(tmp_path)
    out = rig.tick(options={"porch-cam": "front"}, future={"x": 1})
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["result"] == "rejected"


# -- the terminal's own commands ----------------------------------------------------------------------
def test_offer_prepares_a_choice_and_changes_nothing_else(tmp_path, capsys):
    path = tmp_path / "edge.toml"
    path.write_text(BASE)
    before = tomllib.loads(BASE)
    run = lambda *a: firstrun.main([*a, "--config", str(path)])  # noqa: E731
    assert run("offer", "cam", "camera", "--set", f"source={SECRET}") == 0
    assert run("offer", "cam", "camera", "yard", "--set", "source=1") == 0
    assert run("offer", "gps", "gpsd") == 0 and run("offer", "wx", "absent") == 0
    said = capsys.readouterr().out
    after = tomllib.loads(path.read_text())
    assert {k: v for k, v in after.items() if k != "option"} == before and SECRET not in said
    cam, yard, gps, wx = after["option"]
    assert cam["name"] == "camera" and cam["masks"] == before["adapter"][0]["masks"] and yard["source"] == 1
    assert gps["position"] is False and wx == {"sensor": "wx", "name": "absent"}
    assert run("status") == 0 and "may choose yard (camera)" in capsys.readouterr().out
    assert run("offer", "cam", "camera", "yard", "--set", "source=2") == 0  # the same name again replaces it
    assert run("withdraw", "cam", "camera") == 0
    assert [(o["name"], o.get("source")) for o in tomllib.loads(path.read_text())["option"]] == [
        ("gpsd", None), ("absent", None), ("yard", 2)]
    assert run("remove", "gps") == 0
    assert [o["sensor"] for o in tomllib.loads(path.read_text())["option"]] == ["wx", "cam"]


@pytest.mark.parametrize("words", [
    ("cam", "gpsd"), ("cam", "isolated"), ("cam", "camera", "installed"), ("cam", "camera", "Front door"),
    ("nosuch", "camera"), ("wx", "absent", "gone"), ("cam", "camera", "--set", "masks=[]", "--set", "zones=5")])
def test_offer_refuses_what_the_node_would_leave_out(words, tmp_path, capsys):
    path = tmp_path / "edge.toml"
    path.write_text(BASE)
    assert firstrun.main(["offer", *words, "--config", str(path)]) == 1
    assert path.read_text() == BASE and "error:" in capsys.readouterr().err


def test_a_position_is_never_sent_by_a_gps_whose_option_does_not_say_so(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("gps", "gpsd")
    assert rig.sensor("gps").config["position"] is False


# -- limits and details that a mutation run found untested --------------------------------------------
def test_a_swap_stops_only_the_sensor_that_was_chosen_and_reports_no_other_as_off(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("gps", "gpsd")
    gps, wx = rig.sensor("gps"), rig.sensor("wx")
    out = rig.choose("cam", "front")[2]
    assert not any(e["metadata"].get("state") == "disabled" for e in out)
    out = rig.choose("wx", "absent")[2]
    assert gps.stops == 0 and gps.starts == 1 and wx.health.state == "stopped" and rig.sensor("cam").stops == 0
    off = [e for e in out if e["metadata"].get("state") == "disabled"]
    assert [e["sensor_id"] for e in off] == ["porch-wx"]
    assert off[0]["metadata"]["consecutive_failures"] == 0 and off[0]["metadata"]["error"] is None


def test_the_figures_of_the_trial_and_of_the_list():
    assert (opt.MAX_OPTIONS, opt.TRIED_S, opt.FALLBACK_STARTS, opt.FORGIVEN_S) == (8, 300.0, 3, 1800.0)
    assert opt.FRAME["polygon"] == [[0, 0], [1, 0], [1, 1], [0, 1]]


def test_a_sensor_has_eight_options_at_most_and_each_name_once(tmp_path):
    more = "".join(f'\n[[option]]\nsensor = "cam"\nname = "c{i}"\ntype = "camera"\nsource = {i}\n' for i in range(9))
    assert not offered(Rig(tmp_path, BASE + more).tick())
    eight = more[:more.index("c8")].rpartition("[[option]]")[0]
    assert set(offered(Rig(tmp_path, BASE + eight).tick())) == {"installed", *(f"c{i}" for i in range(8))}
    twice = '\n[[option]]\nsensor = "cam"\nname = "c0"\ntype = "camera"\nsource = 5\n'
    assert not offered(Rig(tmp_path, BASE + more[:more.index("c1")].rpartition("[[option]]")[0] + twice).tick())


@pytest.mark.parametrize("kind", ['"presence"', '"isolated"', '["sim-gps"]'])
def test_an_option_of_a_sensor_that_only_the_terminal_changes_does_not_stop_the_node(kind, tmp_path):
    (tmp_path / "edge.toml").write_text(BASE + f'\n[[adapter]]\ntype = {kind}\nid = "odd"\n[[option]]\nsensor = "odd"\n'
                                        'name = "x"\ntype = "camera"\n' + OPTIONS)
    options = opt.SensorOptions(config.load(str(tmp_path / "edge.toml"), {}))
    assert options.sensors() == ["porch-cam", "porch-gps", "porch-wx"]


def test_a_camera_may_have_no_sensor_among_its_choices(tmp_path):
    rig = Rig(tmp_path, BASE + OPTIONS + '\n[[option]]\nsensor = "cam"\nname = "absent"\n')
    assert rig.choose("cam", "front")[0] == rig.choose("cam", "absent")[0] == "applied"
    assert rig.sensor("cam") is None
    rig.tick(301)
    assert rig.saved["options"]["porch-cam"]["state"] == "kept"  # nothing is left that could crash


def test_the_list_is_said_at_the_change_and_hourly_and_not_in_between(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    assert not offered(rig.tick(1800)) and offered(rig.tick(1800))
    rig.choose("wx", "absent")
    assert not offered(rig.tick(3590), "wx") and offered(rig.tick(10), "wx")


def test_a_trial_whose_end_cannot_be_saved_is_tried_again_later(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")

    def full(*a, **k):
        raise OSError(28, "No space left")
    with monkeypatch.context() as m:
        m.setattr("signalweave_edge.remote.tempfile.mkstemp", full)
        rig.tick(300)
        assert rig.node.remote.state.options["porch-cam"]["state"] == "trying"
    rig.tick(299)
    assert rig.saved["options"]["porch-cam"]["state"] == "trying"
    rig.tick(1)
    assert rig.saved["options"]["porch-cam"]["state"] == "kept"


def test_zones_that_come_with_a_choice_of_another_sensor_survive_a_power_cut(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    monkeypatch.setattr(rig.sensor("gps"), "stop", lambda: (_ for _ in ()).throw(PowerCut()))
    with pytest.raises(PowerCut):
        rig.tick(options={"porch-gps": "gpsd"}, real=["porch-gps"],
                 zones={"porch-cam": [{"name": "lawn", "polygon": SQUARE}]})
    again = Rig(tmp_path)
    assert again.sensor("gps").synthetic is False and "lawn" in [z[0] for z in again.sensor("cam").describe_zones()]


def test_a_forgotten_node_offers_nothing(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    for e in rig.tick():
        core.ingest(json.dumps(e), rig.now)
    assert core.sensor_options()
    Attention(core).forget("porch", rig.now + timedelta(hours=2), "ann")
    assert core.sensor_options() == {}


# -- the reviews of 2026-12-24 ------------------------------------------------------------------------
WINDOW = '{ name = "window", polygon = [[0.7, 0.7], [0.9, 0.7], [0.9, 0.9]] }'
SPOILERS = {
    "a setting": f'name = "x"\ntype = "camera"\nzones = "all"\nmasks = [{WINDOW}]',
    "another mask": f'name = "x"\ntype = "camera"\nmasks = [{WINDOW}, {{ name = "m", polygon = [[0, 0], [7, 0]] }}]',
    "its name twice": f'name = "back"\ntype = "camera"\nmasks = [{WINDOW}]',
    "its type": f'name = "x"\ntype = "camra"\nmasks = [{WINDOW}]',
    "one table": f'name = "x"\ntype = "camera"\nzones = "all"\nmasks = {WINDOW}'}


@pytest.mark.parametrize("remote", [True, False])
@pytest.mark.parametrize("why", SPOILERS)
def test_a_mask_in_a_block_that_cannot_be_used_still_counts_and_nothing_is_offered(why, remote, tmp_path, caplog):
    text = BASE.replace('type = "sim-vision"', 'type = "camera"\nsource = 0') + (
        '[[option]]\nsensor = "cam"\nname = "back"\ntype = "camera"\nsource = 1\n'
        '[[option]]\nsensor = "gps"\nname = "gpsd"\ntype = "gpsd"\n'
        f'[[option]]\nsensor = "cam"\n{SPOILERS[why]}\n')
    rig = Rig(tmp_path, text, remote=remote)
    assert {m["name"] for m in rig.sensor("cam").config["masks"]} == {"door", "window"}
    out = rig.tick()
    assert not offered(out) and bool(offered(out, "gps")) is remote
    assert "nothing can be chosen for" in caplog.text and any(r.levelno == logging.WARNING for r in caplog.records)
    if remote:
        assert rig.choose("cam", "back")[0] == "rejected"


def test_without_a_command_key_the_masks_of_the_options_count_too(tmp_path):
    rig = Rig(tmp_path, (BASE + OPTIONS).replace('type = "sim-vision"', 'type = "camera"\nsource = 0'), remote=False)
    assert {m["name"] for m in rig.sensor("cam").config["masks"]} == {"door", "window"}
    assert rig.sensor("cam").config["zones"][0]["name"] == "neighbour"


def test_a_block_for_no_known_sensor_leaves_nothing_to_choose(tmp_path, caplog):
    text = BASE + OPTIONS + f'[[option]]\nsensor = "cma"\nname = "x"\ntype = "camera"\nmasks = [{WINDOW}]\n'
    rig = Rig(tmp_path, text)
    out = rig.tick()
    assert not any(offered(out, s) for s in ("cam", "gps", "wx")) and "any sensor" in caplog.text
    assert "cma" not in caplog.text  # it can be anything


def test_main_starts_with_the_masks_of_the_options_also_without_a_key():
    import inspect

    from signalweave_edge import main
    source = inspect.getsource(main.main)
    assert "sensors_and_options(cfg" in source and "SensorOptions(" not in source


def publish(core, tmp_path, at):
    (tmp_path / "porch.key").write_bytes(KEY)
    sent = []
    mi.publish_commands(core, tmp_path, lambda t, p: sent.append(p), at)
    return sent


def deliver(core, rig, events):
    for e in events:
        core.ingest(json.dumps(e), rig.now)


OFF = {"adapters": {"porch-cam": {"enabled": False}}}
GPS_OFF = {"adapters": {"porch-gps": {"enabled": False}}}


@pytest.mark.parametrize("actor", ["ann", "consent-expiry"])
def test_an_off_that_was_lost_while_the_node_was_away_is_carried_out_although_a_later_one_arrives(actor, tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    deliver(core, rig, rig.tick())
    core.queue_command("porch", OFF, rig.now, actor)
    assert len(publish(core, tmp_path, rig.now)) == 1  # lost: the node is away
    rig.clock += 5
    core.queue_command("porch", GPS_OFF, rig.now, "ann")
    with pytest.raises(ValueError, match="waits for the node"):
        core.queue_command("porch", {"options": {"porch-cam": "front"}, "real": ["porch-cam"]}, rig.now, "ann")
    sent = publish(core, tmp_path, rig.now)
    assert [open_command(KEY, raw, "porch")[0]["set"] for raw in sent] == [GPS_OFF, OFF]  # both at once
    rig.t.commands += sent
    deliver(core, rig, rig.tick())
    assert {"porch-cam", "porch-gps"} == rig.node.disabled and not rig.node.remote_refused
    assert [(c["result"], c["actor"], c["settings"]) for c in core.commands()] == [
        ("applied", "ann", GPS_OFF), ("applied", actor, OFF), ("replaced", actor, OFF)]  # by when they were given
    core.queue_command("porch", {"options": {"porch-cam": "front"}, "real": ["porch-cam"]}, rig.now, "ann")
    rig.t.commands += publish(core, tmp_path, rig.now)
    rig.tick()
    assert rig.sensor("cam").starts == 0 and rig.sensor("cam").config["source"] == SECRET


def test_an_off_that_was_overtaken_by_another_off_is_sent_again_with_a_new_number(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    deliver(core, rig, rig.tick())
    core.queue_command("porch", GPS_OFF, rig.now, "ann")
    core.queue_command("porch", OFF, rig.now, "ann")
    rig.t.commands += publish(core, tmp_path, rig.now)[1:]  # the first of the two is lost
    deliver(core, rig, rig.tick())
    assert len(rig.node.disabled) == 1
    rig.t.commands += publish(core, tmp_path, rig.now)
    deliver(core, rig, rig.tick())
    assert rig.node.disabled == {"porch-cam", "porch-gps"} and not rig.node.remote_refused
    assert {c["result"] for c in core.commands()} == {"applied", "replaced"} and core.verify_audit()


# -- an "off" never waits --------------------------------------------------------------------------------
BIG = {"zones": {f"porch-c{n}": [{"name": f"z{i}", "polygon": [[1e-05, 0.1234567]] * 32} for i in range(16)]
                 for n in range(2)}}


def test_a_command_that_the_node_would_drop_unread_is_refused_and_never_sent(tmp_path):
    from signalweave_core.service import TooLarge
    core = CoreService(":memory:")
    assert validate_settings(BIG) is None
    with pytest.raises(TooLarge, match="in parts"):
        core.queue_command("porch", BIG, T0, "ann")
    assert not core.commands() and not core.audit_log()
    seq = core.queue_command("porch", {"adapters": {"porch-wx": {"enabled": True}}}, T0, "ann")
    core.db.execute("UPDATE node_commands SET settings=? WHERE seq=?", (json.dumps(BIG), seq))  # of an older version
    assert not publish(core, tmp_path, T0) and core.commands()[0]["reason"] == "too_large"


@pytest.mark.parametrize("spare", [0, 1])
def test_the_size_that_is_refused_is_the_size_that_a_node_drops(spare):
    from signalweave_events.commands import MAX_COMMAND_BYTES, command, sign, too_large
    doc = command("porch", 1_700_000_000, T0, {"adapters": {"": {"enabled": False}}})
    pad = "x" * (MAX_COMMAND_BYTES - len(sign(KEY, doc)) + spare)
    doc["set"] = {"adapters": {pad: {"enabled": False}}}
    assert too_large(doc) is bool(spare) is (open_command(KEY, sign(KEY, doc), "porch")[1] == "bad_format")


@pytest.mark.parametrize("sent", [True, False])
def test_an_off_is_sent_at_once_and_what_waits_can_neither_overtake_nor_undo_it(sent, tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    deliver(core, rig, rig.tick())
    on = {"adapters": {"porch-cam": {"enabled": True}, "porch-wx": {"enabled": True}}}
    zones = {"zones": {"porch-cam": [{"name": "lawn", "polygon": SQUARE}]}}
    first = core.queue_command("porch", on, rig.now, "ann", previous={"adapters": {
        "porch-cam": {"enabled": True}, "porch-wx": {"enabled": False}}})
    old = publish(core, tmp_path, rig.now) if sent else []  # still on its way
    for _ in range(4):
        core.queue_command("porch", zones, rig.now, "bob")
    off = core.queue_command("porch", OFF, rig.now, "eve")  # not one too many
    (raw,) = publish(core, tmp_path, rig.now)
    assert open_command(KEY, raw, "porch")[0]["seq"] == off
    got = core.commands()
    assert [(c["settings"], c["state"], c["actor"], c["result"]) for c in got[:2]] == [
        ({"adapters": {"porch-wx": {"enabled": True}}}, "pending", "ann", "no_answer"),  # what is left of the first
        (OFF, "pending", "eve", "no_answer")]
    assert {(c["state"], c["result"]) for c in got[2:]} == {("expired", "replaced")} and len(got) == 7
    assert core.replaced_by("porch", got[0]["seq"])[1] == {"adapters": {"porch-wx": {"enabled": False}}}
    rig.t.commands += [raw, *old]
    deliver(core, rig, rig.tick())
    assert rig.node.disabled == {"porch-cam"} and rig.node.remote_refused.get("replay", 0) == sent
    rig.t.commands += publish(core, tmp_path, rig.now)
    deliver(core, rig, rig.tick())
    assert rig.node.disabled == {"porch-cam"} and core.commands()[0]["state"] == "applied"
    log = core.audit_log()
    assert [d["seq"] for _, k, d in log if k == "node.command.result" and d["reason"] == "replaced"][-1] == first
    assert [d["again"] for _, k, d in log if "again" in d] == [first] and core.verify_audit()


def test_a_choice_that_waits_is_ended_by_an_off_of_its_sensor_but_not_of_another():
    core = CoreService(":memory:")
    choice = {"options": {"porch-cam": "front", "porch-gps": "roof"}, "real": ["porch-cam", "porch-gps"]}
    core.queue_command("porch", choice, T0, "ann")
    core.queue_command("porch", OFF, T0, "ann")
    assert core.commands()[0]["settings"] == {"options": {"porch-gps": "roof"}, "real": ["porch-gps"]}
    core.queue_command("porch", GPS_OFF, T0, "ann")
    assert sorted(c["settings"]["adapters"].popitem()[0] for c in core.commands() if c["state"] == "pending") == [
        "porch-cam", "porch-gps"]


@pytest.mark.parametrize("settings", [{"adapters": {"a": {"enabled": False}, "b": {"enabled": True}}},
                                      {**GPS_OFF, "zones": {"porch-cam": [{"name": "a", "polygon": SQUARE}]}},
                                      {"options": {"porch-wx": "absent"}}])
def test_what_does_more_than_switch_off_waits_like_any_other_change(settings):
    core = CoreService(":memory:")
    first = core.queue_command("porch", {"adapters": {"c": {"enabled": True}}}, T0, "ann")
    core.queue_command("porch", settings, T0, "ann")
    assert [c["seq"] for c in core.due_commands(T0)] == [first]


def test_an_off_is_not_refused_when_too_many_wait_on_all_nodes():
    core = CoreService(":memory:")
    for n in range(100):
        core.queue_command(f"n{n // 5}", {"adapters": {"c": {"enabled": True}}}, T0, "ann")
    with pytest.raises(ValueError, match="too many"):
        core.queue_command("yard", {"adapters": {"c": {"enabled": True}}}, T0, "ann")
    core.queue_command("yard", OFF, T0, "ann")


def test_the_hour_of_a_command_that_waits_begins_when_it_is_sent(tmp_path):
    core, hour = CoreService(":memory:"), timedelta(hours=1)
    first = core.queue_command("porch", {"adapters": {"a": {"enabled": True}}}, T0, "ann")
    second = core.queue_command("porch", {"adapters": {"b": {"enabled": True}}}, T0, "ann")
    publish(core, tmp_path, T0)
    assert publish(core, tmp_path, T0 + hour - timedelta(seconds=1))
    late = T0 + hour  # core looks every 10 s, so a few seconds of it can be lost
    (raw,) = publish(core, tmp_path, late)  # the first ran out
    doc = open_command(KEY, raw, "porch")[0]
    assert doc["seq"] == second and parse_ts(doc["expires"]) == late + hour
    assert publish(core, tmp_path, late + hour - timedelta(seconds=1)) and core.commands()[0]["state"] == "pending"
    assert not publish(core, tmp_path, late + hour) and {c["state"] for c in core.commands()} == {"expired"}
    assert first < second


def test_the_hour_is_not_longer_because_the_command_before_was_answered_soon(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    first = core.queue_command("porch", {"adapters": {"a": {"enabled": True}}}, rig.now, "ann")
    second = core.queue_command("porch", {"adapters": {"b": {"enabled": True}}}, rig.now, "ann")
    publish(core, tmp_path, rig.now)
    rig.clock += 300
    deliver(core, rig, [rig.node._command_result(rig.now, first, "applied", None).to_dict()])
    assert core.commands()[0]["seq"] == second and len(core.commands()) == 2  # an ordinary answer moves nothing
    (raw,) = publish(core, tmp_path, rig.now)
    assert parse_ts(open_command(KEY, raw, "porch")[0]["expires"]) == rig.now + timedelta(hours=1)


def test_what_an_off_moves_behind_it_keeps_the_time_that_it_had(tmp_path):
    core, hour = CoreService(":memory:"), timedelta(hours=1)
    on = [{"adapters": {name: {"enabled": True}}} for name in "abc"]
    core.queue_command("porch", on[0], T0, "ann")
    publish(core, tmp_path, T0)
    core.queue_command("porch", on[1], T0, "ann")  # waits, never sent
    later = T0 + timedelta(minutes=10)
    off = core.queue_command("porch", OFF, later, "ann")
    left = {json.dumps(c["settings"]): c for c in core.commands() if c["state"] == "pending"}
    a, b = left[json.dumps(on[0])], left[json.dumps(on[1])]
    assert (a["seq"], b["seq"]) == (off + 1, off + 2)
    assert parse_ts(a["expires"]) == T0 + hour and parse_ts(b["expires"]) == T0 + 2 * hour
    late = later + 3 * hour  # nothing was closed yet: core was not running
    core.queue_command("porch", OFF, late, "ann")
    assert sorted(c["result"] for c in core.commands()) == ["no_answer"] + ["replaced"] * 2 + ["timed_out"] * 3


def test_an_off_that_could_not_be_published_is_sent_again_after_a_later_one_was_answered(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    first = core.queue_command("porch", GPS_OFF, rig.now, "ann")
    second = core.queue_command("porch", OFF, rig.now, "ann")
    core.db.execute("UPDATE node_commands SET seq=? WHERE state='pending' AND seq>?", (first - 1, second))
    deliver(core, rig, [rig.node._command_result(rig.now, second, "applied", None).to_dict()])
    (cmd,) = core.due_commands(rig.now)
    assert (cmd["settings"], cmd["seq"]) == (GPS_OFF, second + 1)


def test_a_consent_stop_that_another_off_displaced_is_followed_and_not_sent_twice(tmp_path):
    from signalweave_core import privacy_surface as ps
    core = CoreService(":memory:")
    stop = core.queue_command("porch", OFF, T0, "consent-expiry")
    core.queue_command("porch", GPS_OFF, T0, "ann")
    moved = ps._stop_command(core, "porch", "porch-cam", stop)
    assert moved[0] > stop and moved[1:] == ("pending", "consent-expiry")
    by_hand = core.queue_command("porch", OFF, T0, "ann")
    assert ps._stop_command(core, "porch", "porch-cam", stop) == (by_hand, "pending", "ann")
    with core.db:
        ps._cancel_stop(core, "porch", "porch-cam", {"seq": stop}, T0)  # renewed: the person's own "off" stays
    assert {c["result"] for c in core.commands() if c["settings"] == OFF} == {"no_answer", "replaced"}


# -- core's own guess, and the node's word ----------------------------------------------------------------
def test_core_leaves_it_to_the_node_when_its_list_does_not_say(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    core.queue_command("porch", {"options": {"porch-cam": "front"}}, T0, "ann")  # no list
    (raw,) = publish(core, tmp_path, T0)
    rig.t.commands.append(raw)
    deliver(core, rig, rig.tick())
    assert core.commands()[0]["reason"] == "invalid_setting" and not isinstance(rig.sensor("cam"), Real)


def test_a_command_that_was_sent_is_not_closed_by_a_newer_list(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    core.queue_command("porch", {"options": {"porch-cam": "front"}}, rig.now, "ann")
    assert publish(core, tmp_path, rig.now)
    deliver(core, rig, rig.tick())  # the list that calls it real comes now
    assert publish(core, tmp_path, rig.now + timedelta(minutes=2)) and core.commands()[0]["state"] == "pending"


@pytest.mark.parametrize("answer, state", [("applied", "applied"), ("rejected", "rejected")])
def test_what_the_node_applied_wins_over_cores_own_refusal(answer, state, tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    seq = core.queue_command("porch", GPS_OFF, rig.now, "ann")
    core.fail_command("porch", seq, "no_key", rig.now)
    deliver(core, rig, [rig.node._command_result(rig.now, seq, answer, None).to_dict()])
    assert core.commands()[0]["state"] == state and core.commands()[0]["reason"] == (
        None if answer == "applied" else "no_key")
    deliver(core, rig, [rig.node._command_result(rig.now, seq, "rejected", "failed").to_dict()])
    assert core.commands()[0]["state"] == state


def test_a_command_that_expired_does_not_hold_up_the_next_nor_one_node_another(tmp_path):
    core = CoreService(":memory:")
    first = core.queue_command("porch", {"adapters": {"a": {"enabled": True}}}, T0, "ann", ttl_s=60)
    second = core.queue_command("porch", {"adapters": {"b": {"enabled": True}}}, T0, "ann")
    other = core.queue_command("yard", {"adapters": {"b": {"enabled": False}}}, T0, "ann")
    assert [(c["node_id"], c["seq"]) for c in core.due_commands(T0)] == [("porch", first), ("yard", other)]
    core.mark_published("yard", other, T0)
    assert [c["seq"] for c in core.due_commands(T0 + timedelta(seconds=10))] == [first]
    assert ("porch", second) in [(c["node_id"], c["seq"]) for c in core.due_commands(T0 + timedelta(seconds=61))]
    assert "yard" not in {c["node_id"] for c in core.due_commands(T0 + timedelta(seconds=29))}
    assert "yard" in {c["node_id"] for c in core.due_commands(T0 + timedelta(seconds=30))}
    core.queue_command("yard", {"options": {"a": "x"}}, T0, "ann")  # another sensor than the one that waits
    core.queue_command("yard", {"options": {"b": "x"}}, T0 + timedelta(hours=2), "ann")  # that one has expired


def test_zones_wait_for_a_choice_of_their_sensor(tmp_path):
    core = CoreService(":memory:")
    core.queue_command("porch", {"options": {"porch-cam": "back"}}, T0, "ann")
    zones = [{"name": "lawn", "polygon": SQUARE}]
    with pytest.raises(ValueError, match="waits for the node"):
        core.queue_command("porch", {"zones": {"porch-cam": zones}}, T0, "ann")
    core.queue_command("porch", {"zones": {"porch-side": zones}}, T0, "ann")


@pytest.mark.parametrize("name, real", [("front", None), ("front", ["porch-gps"]), ("installed", ["porch-cam"])])
def test_the_node_refuses_a_choice_that_is_not_what_the_person_was_asked_about(name, real, tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "back")
    was = rig.sensor("cam")
    options = {"porch-cam": name, **({"porch-gps": "gpsd"} if real == ["porch-gps"] else {})}
    out = rig.tick(options=options, **({"real": real} if real else {}))
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["reason"] == "invalid_setting"
    assert rig.sensor("cam") is was


@pytest.mark.parametrize("real", [[], "porch-cam", ["porch-gps"], ["porch-cam"] * 2, [1], [["porch-cam"]], None])
def test_real_only_names_sensors_that_are_chosen(real):
    assert validate_settings({"options": {"porch-cam": "front"}, "real": real})
    assert validate_settings({"real": ["porch-cam"]})


def test_a_camera_that_calls_itself_synthetic_is_a_real_sensor():
    from signalweave_events.commands import starts_real
    assert starts_real("front", "camera", True) and starts_real("front", None, True)
    assert starts_real("odd", "sim-gps", False)
    assert not starts_real("absent", None, True) and not starts_real("installed", "sim-gps", True)


def test_core_does_not_sign_a_choice_that_became_real_after_the_person_was_asked(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    core.queue_command("porch", {"options": {"porch-cam": "front"}}, rig.now, "ann")
    for e in rig.tick():
        core.ingest(json.dumps(e), rig.now)
    assert not publish(core, tmp_path, rig.now) and core.commands()[0]["reason"] == "invalid_setting"
    core.queue_command("porch", {"options": {"porch-cam": "installed"}}, rig.now, "ann")
    assert len(publish(core, tmp_path, rig.now)) == 1


def test_the_answer_leaves_after_what_the_choice_changed(tmp_path):
    rig = Rig(tmp_path)
    rig.tick()
    kinds = [e["event_type"] for e in rig.choose("cam", "front")[2]]
    assert kinds.index("node.command") > max(i for i, k in enumerate(kinds) if k in (
        "sensor.option", "sensor.adapter", "sensor.zones"))


def test_a_choice_whose_file_is_in_place_is_applied_although_the_directory_cannot_be_synced(tmp_path, monkeypatch):
    rig, sync, left = Rig(tmp_path), os.fsync, [1]

    def fsync(fd):
        import stat
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            left.clear()
        if not left:  # from then on nothing can be written
            raise OSError(5, "Input/output error")
        sync(fd)
    monkeypatch.setattr("signalweave_edge.remote.os.fsync", fsync)
    result = rig.choose("cam", "front")[0]
    now = rig.sensor("cam").config.get("source")
    monkeypatch.undo()
    real = config._registry()
    monkeypatch.setattr(config, "_registry", lambda: {**real, "camera": Real, "gpsd": Real})
    again = Rig(tmp_path)
    assert result == "applied" and now == SECRET == again.sensor("cam").config.get("source")
    assert again.node.remote.state.last_result == "applied"


@pytest.mark.parametrize("exc, says", [
    (FileNotFoundError(2, "No such file", "/home/ann/secret.onnx"), "FileNotFoundError: No such file or directory"),
    (ConnectionError("rtsp://ann:hunter2@10.0.0.7 refused"), "ConnectionError"),
    (RuntimeError("/home/ann/secret"), "RuntimeError"), (PermissionError(13, "/home/ann"), "Permission denied"),
    (ModuleNotFoundError("No module named 'cv2' in /home/ann", name="cv2"), "Python package cv2 is missing"),
    (ImportError("/home/ann/x.so", name="/home/ann/x.so"), "ImportError"),
    (__import__("socket").gaierror(-2, "ann.example"), "the address was not found")])
def test_the_log_says_what_is_wrong_and_repeats_no_foreign_text(exc, says, tmp_path, caplog, monkeypatch):
    rig = Rig(tmp_path)

    def broken(now):
        raise exc
    monkeypatch.setattr(rig.sensor("gps"), "poll", broken)
    rig.tick()
    assert "adapter porch-gps failed: " in caplog.text and says in caplog.text
    if says == "RuntimeError":
        assert "in test_sensor_options.py, line " in caplog.text  # at least where
    assert "ann" not in caplog.text and "hunter2" not in caplog.text
    assert "ann" not in json.dumps(rig.node.status())


def test_what_an_adapter_says_itself_is_in_the_log(tmp_path, caplog, monkeypatch):
    from signalweave_adapter_gps.gpsd import GpsdGps
    from signalweave_sdk import Reason
    rig = Rig(tmp_path)
    monkeypatch.setattr(rig.sensor("gps"), "poll", lambda now: (_ for _ in ()).throw(TimeoutError(Reason("no fix"))))
    rig.tick()
    assert "failed: TimeoutError: no fix" in caplog.text and GpsdGps


# -- a restart decides nothing that a person did not ---------------------------------------------------
SIMULATED = """
[[option]]
sensor = "cam"
name = "simulated"
type = "sim-vision"
"""
REAL_CAM = BASE.replace('type = "sim-vision"', 'type = "camera"')


@pytest.mark.parametrize("text, chosen", [(REAL_CAM + SIMULATED, "simulated"), (BASE + OPTIONS, "front")])
def test_crashes_from_before_a_choice_do_not_count_against_it(text, chosen, tmp_path, caplog):
    from signalweave_edge.restart_guard import RestartGuard

    def boot(minute):
        guard = RestartGuard(str(tmp_path / "starts"))
        guard.begin(T0 + timedelta(minutes=minute))
        guard.mark_started(T0 + timedelta(minutes=minute))
        return Rig(tmp_path, text, guard=guard)
    for minute in range(4):  # three crashes or power cuts, and the run in which it is chosen
        rig = boot(minute)
    assert rig.choose("cam", chosen)[0] == "applied"
    rig.node.stop(rig.now)
    rig.node.guard.clean_stop()
    assert running(boot(5).tick()) == chosen and "goes back" not in caplog.text


def starts():
    return [a.starts for a in Real.made]


def test_crashes_never_start_a_real_sensor_in_the_place_of_a_simulated_one(tmp_path):
    rig = Rig(tmp_path, REAL_CAM + SIMULATED)
    assert rig.choose("cam", "simulated")[0] == "applied"
    for prior in (0, 3, 9):
        Real.made = []
        rig = Rig(tmp_path, REAL_CAM + SIMULATED, prior=prior)
        assert rig.sensor("cam").synthetic and not any(starts()) and running(rig.tick()) == "simulated"
    rig.node.stop(rig.now)
    assert Rig(tmp_path, REAL_CAM + SIMULATED).sensor("cam").synthetic


@pytest.mark.parametrize("how", ["not made", "a broken block", "a block for no known sensor"])
def test_a_simulated_choice_that_cannot_be_had_leaves_the_real_sensor_off(how, tmp_path, monkeypatch, caplog):
    text = REAL_CAM + SIMULATED
    Rig(tmp_path, text).choose("cam", "simulated")
    Real.made = []
    if how == "not made":
        def broken(*a):
            raise ImportError(SECRET)
        monkeypatch.setattr(opt.SensorOptions, "build", broken)
    else:
        more = {"a broken block": 'sensor = "cam"\nname = "x"\ntype = "gpsd"',
                "a block for no known sensor": 'sensor = "camm"\nname = "x"\ntype = "camera"'}[how]
        text += "\n[[option]]\n" + more
    rig = Rig(tmp_path, text)
    out = rig.tick() + rig.tick()
    assert not any(starts()) and rig.node.disabled == {"porch-cam"} and "is switched off" in caplog.text
    assert [e["metadata"]["state"] for e in out if e["event_type"] == "sensor.health"
            and e["sensor_id"] == "porch-cam"] == ["disabled"]
    assert not Rig(tmp_path, text).sensor("cam").starts  # nor at the next start
    rig = Rig(tmp_path, text)
    rig.tick(adapters={"porch-cam": {"enabled": True}})  # a person may
    assert rig.sensor("cam").starts == 1


def test_a_simulated_choice_ends_with_what_is_installed_when_a_person_edits_the_node(tmp_path):
    Rig(tmp_path, REAL_CAM + SIMULATED).choose("cam", "simulated")
    rig = Rig(tmp_path, REAL_CAM)  # `sensor withdraw`
    assert rig.sensor("cam").starts == 1 and not rig.node.disabled and not rig.node.remote.state.options


def test_a_real_choice_that_cannot_be_made_goes_back_to_what_is_installed(tmp_path, monkeypatch):
    Rig(tmp_path).choose("cam", "front")
    monkeypatch.setattr(opt.SensorOptions, "build", lambda *a: 1 / 0)
    rig = Rig(tmp_path)
    assert rig.sensor("cam").synthetic and not rig.node.disabled


def runs(rig):
    return rig.saved["options"]["porch-cam"]["runs"]


def test_only_runs_with_the_choice_that_did_not_end_cleanly_count_against_it(tmp_path, caplog):
    for _ in range(4):
        rig = Rig(tmp_path)  # crashes from before
    rig.choose("cam", "front")
    assert runs(rig) == 1
    rig.node.stop(rig.now)
    assert runs(rig) == 0
    for _ in range(4):
        rig = Rig(tmp_path)
        rig.node.stop(rig.now)  # clean restarts, as many as you like
    for n in (1, 2, 3):
        rig = Rig(tmp_path)  # and now it crashes
        assert rig.sensor("cam").starts == 1 and runs(rig) == n
    assert "goes back" not in caplog.text
    assert Rig(tmp_path).sensor("cam").synthetic and "ended uncleanly 3 times with front on trial" in caplog.text


def test_the_state_says_whether_a_choice_stands_in_for_a_real_sensor_and_counts_no_runs_then(tmp_path):
    rig = Rig(tmp_path, REAL_CAM + OPTIONS + SIMULATED)
    for name, instead in (("front", False), ("simulated", True)):
        rig.choose("cam", name)
        assert (rig.saved["options"]["porch-cam"]["instead_of_real"], runs(rig)) == (instead, int(not instead))
        rig.node.stop(rig.now)
        assert runs(rig) == 0
    rig = Rig(tmp_path, BASE + SIMULATED)
    rig.choose("cam", "simulated")
    assert rig.saved["options"]["porch-cam"]["instead_of_real"] is False and runs(rig) == 1


def test_runs_in_which_the_sensor_is_switched_off_do_not_count_against_its_choice(tmp_path, caplog):
    rig = Rig(tmp_path)
    rig.tick(adapters={"porch-cam": {"enabled": False}})
    rig.choose("cam", "front")
    assert runs(rig) == 0
    for _ in range(5):  # something else crashes the node
        rig = Rig(tmp_path)
    assert runs(rig) == 0 and rig.node.remote.state.running("porch-cam") == "front" and "goes back" not in caplog.text
    rig.tick(adapters={"porch-cam": {"enabled": True}})
    assert runs(rig) == 1  # from here on it may be the one
    rig.node.stop(rig.now)
    assert runs(rig) == 0
    for _ in range(4):
        rig = Rig(tmp_path)
    assert rig.sensor("cam").synthetic and "ended uncleanly 3 times" in caplog.text


@pytest.mark.parametrize("damage", ["{", "[]", "5", "null", "", '{"adapters": 5}', "[" * 100_000, None])
def test_a_state_that_cannot_be_read_starts_no_real_sensor(damage, tmp_path, monkeypatch, caplog):
    rig = Rig(tmp_path, REAL_CAM + SIMULATED)
    rig.choose("cam", "simulated")
    Real.made = []
    if damage is None:  # as a file of another user
        read = type(tmp_path).read_text

        def refuse(path, *a, **kw):
            if path.name == "remote.json":
                raise PermissionError(13, "no")
            return read(path, *a, **kw)
        with monkeypatch.context() as m:
            m.setattr(type(tmp_path), "read_text", refuse)
            rig = Rig(tmp_path, REAL_CAM + SIMULATED)
    else:
        (tmp_path / "remote.json").write_text(damage)
        rig = Rig(tmp_path, REAL_CAM + SIMULATED)
    out = rig.tick()
    assert rig.node.disabled == {"porch-cam"} and not any(starts()) and "cannot be read" in caplog.text
    assert "disabled" in [e["metadata"].get("state") for e in out if e["sensor_id"] == "porch-cam"]
    rig = Rig(tmp_path, REAL_CAM + SIMULATED)  # nor at the next start, when the file is good again
    assert rig.node.disabled == {"porch-cam"}
    rig.tick(adapters={"porch-cam": {"enabled": True}})  # a person may
    assert rig.sensor("cam").starts == 1


@pytest.mark.parametrize("on", [True, False])
def test_core_lists_what_the_node_switched_off_by_itself_until_a_person_switched_it(on, tmp_path):
    (tmp_path / "remote.json").write_text("{")
    core, rig = CoreService(":memory:"), Rig(tmp_path, REAL_CAM + SIMULATED)

    def causes(**settings):
        for event in rig.tick(31, **settings):
            assert core.ingest(json.dumps(event), rig.now) in ("accepted", "duplicate")
        return [(i["sensor"], i["cause"]) for g in Attention(core).report(rig.now)["nodes"] for i in g["issues"]]

    assert causes() == [("porch-cam", "state_unreadable")] and core.left_off() == {("porch", "porch-cam")}
    rig = Rig(tmp_path, REAL_CAM + SIMULATED, clock=rig.clock)  # the file is good again, and nobody has decided
    causes(adapters={"porch-gps": {"enabled": True}})
    assert core.left_off() == {("porch", "porch-cam")} and rig.saved["left_off"] == ["porch-cam"]
    causes(adapters={"porch-cam": {"enabled": on}})
    assert not core.left_off() and "left_off" not in rig.saved
    assert ("porch-cam" in rig.node.disabled) is not on
    for _ in range(25):
        listed = causes()
    assert listed == []
    rig = Rig(tmp_path, REAL_CAM + SIMULATED, clock=rig.clock)
    assert causes() == [] and not core.left_off()


@pytest.mark.parametrize("saved", [5, None, "porch-cam", [5, None, ["x"]], ["porch-gps"], {"porch-cam": 1}])
def test_a_damaged_list_of_what_was_left_off_counts_as_none(saved, tmp_path):
    (tmp_path / "remote.json").write_text(json.dumps({"adapters": {"porch-cam": False}, "left_off": saved}))
    rig = Rig(tmp_path)
    assert rig.node.disabled == {"porch-cam"} and rig.node.remote.state.left_off == []


def test_the_description_of_a_camera_names_the_choice_at_the_very_change(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path, REAL_CAM + OPTIONS)

    def pass_on(events):
        for event in events:
            assert core.ingest(json.dumps(event), rig.now) == "accepted"
    pass_on(rig.tick())
    when = []
    for name in ("front", "back", "installed"):
        pass_on(rig.choose("cam", name)[2])
        when.append(format_ts(rig.now))
        pass_on(rig.tick(400))
    rig.clock += 120
    cameras.update(core, rig.now)
    records, _ = cameras.setups(core, T0)["porch", "porch-cam"]
    assert [(parse_ts(r["at"]), r["was"].get("choice"), r.get("choice")) for r in records] == [
        (parse_ts(when[0]), None, "front"), (parse_ts(when[1]), "front", "back"), (parse_ts(when[2]), "back", None)]


def test_without_a_state_file_nothing_was_set(tmp_path, caplog):
    rig = Rig(tmp_path, REAL_CAM + SIMULATED)
    assert not rig.node.disabled and rig.sensor("cam").starts == 1 and "cannot be read" not in caplog.text


def test_an_on_that_takes_the_node_down_is_not_called_applied(tmp_path, monkeypatch):
    rig = Rig(tmp_path, REAL_CAM + OPTIONS)
    rig.tick(adapters={"porch-cam": {"enabled": False}})
    monkeypatch.setattr(Real, "start", lambda self: (_ for _ in ()).throw(KeyboardInterrupt))
    change = {"adapters": {"porch-cam": {"enabled": True}}, "options": {"porch-wx": "absent"}}
    with pytest.raises(KeyboardInterrupt):
        rig.tick(**change)
    rig = Rig(tmp_path, REAL_CAM + OPTIONS, clock=rig.clock)
    state = rig.node.remote.state
    assert "porch-cam" in rig.node.disabled and state.running("porch-wx") == "absent"
    assert (state.last_result, state.last_reason) == ("rejected", "failed")
    monkeypatch.undo()


@pytest.mark.parametrize("text, name, instead", [
    (REAL_CAM + SIMULATED, "simulated", True), (REAL_CAM + OPTIONS, "front", False), (BASE + OPTIONS, "front", False)])
def test_a_choice_that_an_older_version_saved_learns_whether_it_stands_in_for_a_real_sensor(
        text, name, instead, tmp_path):
    rig = Rig(tmp_path, text)
    rig.choose("cam", name)
    saved = rig.saved
    del saved["options"]["porch-cam"]["instead_of_real"]
    saved["options"]["porch-cam"]["runs"] = 3 if instead else 0
    (tmp_path / "remote.json").write_text(json.dumps(saved))
    Real.made = []
    rig = Rig(tmp_path, text)
    assert rig.saved["options"]["porch-cam"]["instead_of_real"] is instead
    assert rig.node.remote.state.running("porch-cam") == name and any(starts()) is not instead


@pytest.mark.parametrize("wrong", ["Infinity", "-Infinity", "NaN", "1.5", "-1", "true", "null", '"7"', "1e400",
                                   "9223372036854775808"])
def test_a_number_that_is_none_does_not_stop_the_node_nor_forget_the_rest(wrong, tmp_path):
    (tmp_path / "remote.json").write_text(
        '{"adapters": {"porch-gps": false}, "zones": {}, "last_seq": %s, "known_from": %s, "done": [%s]}' % (
            (wrong,) * 3))
    rig = Rig(tmp_path)
    state = rig.node.remote.state
    assert rig.node.disabled == {"porch-gps"} and (state.last_seq, state.done) == (0, []) and state.known_from


def test_the_numbers_that_are_kept_are_the_last_ones_and_a_damaged_list_counts_as_none(tmp_path):
    path = str(tmp_path / "s.json")
    state = RemoteState(path)
    state.remember_from(7)
    for seq in range(10, 10 + KEEP_DONE):
        state.answered(seq, "applied", None)
        state.answered(seq, "applied", None)
    state.answered(500, "rejected", "failed")
    assert (state.known_from, len(state.done), state.last_seq) == (7, KEEP_DONE, 500)
    state.answered(501, "applied", None)
    assert (state.known_from, state.done[0], state.done[-1], len(state.done)) == (11, 11, 501, KEEP_DONE)
    state.save()
    again = RemoteState(path)
    assert (again.known_from, again.done) == (11, state.done)
    (tmp_path / "s.json").write_text('{"last_seq": 5, "last_result": "rejected", "known_from": 3, "done": 5}')
    again = RemoteState(path)
    assert (again.known_from, again.done) == (None, [])
    again.remember_from(9)
    assert (again.known_from, again.done) == (5, [])


def said(rig, seq, settings, ends):
    raw = sign(KEY, {"v": 1, "id": "c" * 32, "node": "porch", "seq": seq, "set": settings,
                     "expires": format_ts(rig.now + ends)})
    return [e.metadata for e in rig.node._on_command(raw, rig.now) if e.event_type == "node.command"]


def test_a_command_that_is_not_for_the_node_gets_no_answer_at_all(tmp_path):
    rig, off = Rig(tmp_path), {"adapters": {"porch-gps": {"enabled": False}}}
    assert rig.node._on_command(b"{}", rig.now) == []
    said(rig, 7, off, timedelta(hours=1))
    assert said(rig, 6, off, timedelta(hours=1)) == [] and rig.node.remote_refused["replay"] == 1
    assert said(Rig(tmp_path, remote=False), 8, off, timedelta(hours=1)) == []


def test_without_options_too_a_state_that_cannot_be_read_is_replaced_at_once(tmp_path):
    (tmp_path / "remote.json").write_text("{")
    assert Rig(tmp_path, REAL_CAM).saved["adapters"] == {"porch-cam": False}


@pytest.mark.parametrize("ends, ok", [(timedelta(0), True), (timedelta(seconds=-1), False), (timedelta(hours=25), True),
                                      (timedelta(hours=25, seconds=1), False)])
def test_a_command_is_good_until_its_very_end_and_for_a_day_at_most(ends, ok, tmp_path, caplog):
    rig = Rig(tmp_path)
    answer = {"seq": 7, "result": "applied" if ok else "rejected", "reason": None if ok else "expired"}
    for _ in range(2):  # asked again, it says the same
        assert said(rig, 7, {"adapters": {"porch-gps": {"enabled": False}}}, ends) == [answer]
    assert ("settings command 7: applied" if ok else "settings command 7: rejected (expired)") in caplog.messages


@pytest.mark.parametrize("was, reason", [([100], None), ([100, 101], None), ([99], "failed"), ([99, 100], "failed")])
def test_a_command_is_refused_if_any_earlier_number_is_from_before_the_node_kept_them(was, reason, tmp_path):
    rig = Rig(tmp_path)
    rig.node.remote.state.known_from = 100
    (answer,) = said(rig, 200, {"adapters": {"porch-gps": {"enabled": True}}, "was": was}, timedelta(hours=1))
    assert answer["reason"] == reason


def test_switching_on_what_is_on_does_nothing_and_a_switch_forgets_the_failures(tmp_path):
    rig = Rig(tmp_path, REAL_CAM + OPTIONS)
    cam = rig.sensor("cam")
    assert rig.node._set_enabled(cam, True, rig.now) == [] and (cam.starts, cam.stops) == (1, 0)
    for on in (False, True):
        cam.health.consecutive_failures, cam.health.last_error = 4, "TimeoutError"
        assert len(rig.node._set_enabled(cam, on, rig.now)) == 1
        assert (cam.health.consecutive_failures, cam.health.last_error) == (0, None)


def test_a_broken_block_does_not_switch_off_a_real_sensor_that_had_a_real_choice(tmp_path):
    Rig(tmp_path, REAL_CAM + OPTIONS).choose("cam", "front")
    rig = Rig(tmp_path, REAL_CAM + OPTIONS + '\n[[option]]\nsensor = "cam"\nname = "x"\ntype = "gpsd"\n')
    assert not rig.node.disabled and rig.node.remote.state.running("porch-cam") == "installed"


def test_a_state_that_cannot_be_read_has_no_last_number_and_a_short_key_is_none(tmp_path):
    (tmp_path / "s.json").write_text("{")
    state = RemoteState(str(tmp_path / "s.json"))
    assert state.unreadable and state.last_seq == 0
    (tmp_path / "s.json").write_text('{"known_from": 0}')
    assert RemoteState(str(tmp_path / "s.json")).known_from == 0
    assert RemoteControl(b"k" * MIN_KEY_LENGTH, state).key
    with pytest.raises(ValueError):
        RemoteControl(b"k" * (MIN_KEY_LENGTH - 1), state)


def test_a_state_that_cannot_be_read_is_kept_beside_the_new_one(tmp_path):
    path, kept = tmp_path / "s.json", tmp_path / "s.json.unreadable"
    for said in ('{"first', '{"second'):
        path.write_text(said)
        state = RemoteState(str(path))
        assert path.read_text() == said  # a crash now must not make it look like a node on which nothing was set
        state.save()
        assert kept.read_text() == said and not RemoteState(str(path)).unreadable
    kept.unlink()
    kept.mkdir()  # it cannot be kept, and the node starts all the same
    path.write_text("{")
    state = RemoteState(str(path))
    state.save()
    assert state.unreadable and not RemoteState(str(path)).unreadable
    assert {p.name for p in tmp_path.iterdir()} == {"s.json", "s.json.unreadable"}


def test_a_state_of_somebody_else_is_kept_although_it_cannot_be_linked(tmp_path, monkeypatch):
    path, kept = tmp_path / "s.json", tmp_path / "s.json.unreadable"
    kept.write_text("older")
    path.write_text('{"theirs')

    def refused(*_):
        raise PermissionError
    monkeypatch.setattr(os, "link", refused)
    state = RemoteState(str(path))
    assert state.unreadable and kept.read_text() == "older" and path.read_text() == '{"theirs'
    whole = os.replace

    def cut_off(a, b):
        if str(b) == str(path):
            raise OSError
        whole(a, b)
    with monkeypatch.context() as m:
        m.setattr(os, "replace", cut_off)
        with pytest.raises(OSError):
            state.save()
    assert not path.exists() and kept.read_text() == '{"theirs'
    again = RemoteState(str(path))  # nothing is there, but that is not "nothing was set"
    assert again.unreadable
    for _ in range(2):
        again.save()
    assert kept.read_text() == '{"theirs' and not RemoteState(str(path)).unreadable


def test_a_link_that_leads_nowhere_is_not_a_node_on_which_nothing_was_set(tmp_path):
    (tmp_path / "s.json").symlink_to(tmp_path / "gone" / "s.json")
    assert RemoteState(str(tmp_path / "s.json")).unreadable
    assert not RemoteState(str(tmp_path / "new.json")).unreadable


def test_nor_is_a_directory_that_cannot_be_entered(tmp_path, monkeypatch):
    def refused(*_, **__):
        raise PermissionError
    monkeypatch.setattr(os, "lstat", refused)
    monkeypatch.setattr("pathlib.Path.read_text", refused)
    assert RemoteState(str(tmp_path / "s.json")).unreadable


def test_a_choice_that_is_kept_has_no_runs_to_count(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")
    rig.tick(10)
    rig.tick(400)
    before = rig.saved
    rig.node.stop(rig.now)
    assert before["options"]["porch-cam"]["state"] == "kept" and rig.saved == before


def test_a_long_run_forgives_those_before_it(tmp_path, monkeypatch):
    Rig(tmp_path).choose("cam", "front")
    Rig(tmp_path)
    rig = Rig(tmp_path)
    rig.sensor("cam").fails = True  # the device is missing, so the trial goes on
    rig.mono = rig.node._began = 5000.0  # what a clock says at the start does not matter
    rig.tick(opt.FORGIVEN_S - 1)
    assert runs(rig) == 3
    writes, save = [], rig.node.remote.state.save
    monkeypatch.setattr(rig.node.remote.state, "save", lambda: (writes.append(1), save()))
    for _ in range(3):
        rig.tick(1)
        assert len(writes) == 1
    assert runs(rig) == 1 and rig.saved["options"]["porch-cam"]["state"] == "trying"
    for _ in range(2):
        assert not Rig(tmp_path).sensor("cam").synthetic
    assert Rig(tmp_path).sensor("cam").synthetic


@pytest.mark.parametrize("wrong", [None, "3", -4, True, 2.5])
def test_a_count_that_was_edited_counts_as_none(wrong, tmp_path):
    Rig(tmp_path).choose("cam", "front")
    saved = json.loads((tmp_path / "remote.json").read_text())
    saved["options"]["porch-cam"]["runs"] = wrong
    (tmp_path / "remote.json").write_text(json.dumps(saved))
    rig = Rig(tmp_path)
    assert runs(rig) == 1 and not rig.sensor("cam").synthetic


def test_two_runs_are_forgiven_as_well(tmp_path):
    Rig(tmp_path).choose("cam", "front")
    rig = Rig(tmp_path)
    rig.sensor("cam").fails = True
    rig.tick(opt.FORGIVEN_S)
    assert runs(rig) == 1


def test_choosing_what_is_chosen_already_does_not_begin_a_new_trial(tmp_path):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")
    rig.tick(10)
    rig.tick(400)
    before = rig.saved["options"]
    assert rig.choose("cam", "front")[0] == "applied" and rig.saved["options"] == before
    rig.choose("cam", "back")
    rig = Rig(tmp_path)  # after a crash
    assert rig.choose("cam", "back")[0] == "applied" and runs(rig) == 2


def test_the_list_says_at_once_that_a_fallback_is_settled(tmp_path):
    Rig(tmp_path).choose("cam", "front")
    rig = Rig(tmp_path, prior=3)
    assert offered(rig.tick())["front"]["fallback"]
    assert offered(rig.choose("cam", "installed")[2])["front"]["fallback"] is False


def test_zones_that_the_camera_does_not_take_change_nothing(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")
    before = list(rig.sensor("cam").zones)

    def no(*a):
        raise ValueError
    monkeypatch.setattr(Real, "check_remote", no)
    out = rig.tick(zones={"porch-cam": [{"name": "drive", "polygon": SQUARE}]})
    assert next(e for e in out if e["event_type"] == "node.command")["metadata"]["reason"] == "invalid_setting"
    assert rig.sensor("cam").zones == before and "option_zones" not in rig.saved


# -- an "off" is for good, or it is not said to be --------------------------------------------------------
def test_an_off_that_cannot_be_saved_is_carried_out_but_not_called_applied(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.tick(adapters={"porch-wx": {"enabled": False}})

    def full(*a, **k):
        raise OSError(28, "No space left")
    with monkeypatch.context() as m:
        m.setattr("signalweave_edge.remote.tempfile.mkstemp", full)
        out = rig.tick(adapters={"porch-cam": {"enabled": False}, "porch-gps": {"enabled": False},
                                 "porch-wx": {"enabled": True}})
        said = next(e for e in out if e["event_type"] == "node.command")["metadata"]
        assert (said["result"], said["reason"]) == ("rejected", "failed")
        assert rig.node.disabled == {"porch-cam", "porch-gps", "porch-wx"}  # and nothing is switched on
        assert {e["sensor_id"] for e in out if e["metadata"].get("state") == "disabled"} == {"porch-cam", "porch-gps"}
        assert Rig(tmp_path).node.disabled == {"porch-wx"}  # this is why
        # the same again, while the disk is full: still no promise
        again = rig.tick(adapters={"porch-cam": {"enabled": False}})
        assert next(e for e in again if e["event_type"] == "node.command")["metadata"]["result"] == "rejected"
        writes, save = [], rig.node.remote.state.save
        monkeypatch.setattr(rig.node.remote.state, "save", lambda: (writes.append(1), save()))
        for _ in range(29):
            rig.tick(10)
        assert not writes
        rig.tick(10)
        assert len(writes) == 1
    rig.tick(290)
    assert Rig(tmp_path).node.disabled == {"porch-wx"}
    rig.tick(10)  # there is space again: the node sees to it
    assert Rig(tmp_path).node.disabled == {"porch-cam", "porch-gps", "porch-wx"} and len(writes) == 2
    rig.tick(400)
    assert len(writes) == 2


def test_an_off_whose_stop_takes_the_node_down_is_remembered_and_an_on_is_not(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    rig.choose("cam", "front")

    def dies(*a):
        raise PowerCut
    with monkeypatch.context() as m:
        m.setattr(Real, "stop", dies)
        with pytest.raises(PowerCut):
            rig.tick(adapters={"porch-cam": {"enabled": False}})
    rig = Rig(tmp_path)
    assert rig.node.disabled == {"porch-cam"} and not rig.sensor("cam").starts
    with monkeypatch.context() as m:
        m.setattr(Real, "start", dies)
        with pytest.raises(PowerCut):
            rig.tick(adapters={"porch-cam": {"enabled": True}})
    assert Rig(tmp_path).node.disabled == {"porch-cam"}  # or the node could never start again


def test_a_restart_keeps_more_than_one_command_can_say(tmp_path):
    many = {f"s{n}": False for n in range(40)}
    zones = {f"c{n}": [{"name": "a", "polygon": SQUARE}] for n in range(20)}
    (tmp_path / "remote.json").write_text(json.dumps({
        "last_seq": 4, "adapters": {**many, "porch-gps": False, "bad id": False, "s1": 0},
        "zones": {**zones, "bad id": [], "c1": [5]}}))
    rig = Rig(tmp_path)
    state = rig.node.remote.state
    assert rig.node.disabled == {"porch-gps"} and len(state.adapters) == 40 and len(state.zones) == 19
    assert "s1" not in state.adapters and "bad id" not in {**state.adapters, **state.zones}


@pytest.mark.parametrize("name, ok", [
    ("aabbccddeeff", False), ("a" + "0123456789abcdef" * 2, False), ("cam-aa-bb-cc-dd-ee-ff", False),
    ("a_b-c-d_e_f0__12345", False), ("x-deadbeefcafe-y", False), ("d" + "0" * 31, False),
    ("cam-aabbccddeef", True), ("cam-abbccddeeff", True), ("usb-camera-2", True), ("back-door-cafe", True),
    ("ch-0123456789", True), ("facade", True)])
def test_an_option_name_holds_no_address_and_no_serial_number(name, ok):
    from signalweave_events.commands import option_name_ok
    from signalweave_events.privacy import conforming
    assert option_name_ok(name) is ok
    assert conforming("sensor.option", {"option": name}) ["option"] == (name if ok else None)


# -- the terminal, again ------------------------------------------------------------------------------
@pytest.fixture
def edge(tmp_path):
    path = tmp_path / "edge.toml"
    path.write_text(BASE)
    path.chmod(0o600)
    old = os.umask(0o022)
    yield path, lambda *a: firstrun.main([*a, "--config", str(path)])
    os.umask(old)


def test_every_file_written_stays_as_private_as_it_was(edge, monkeypatch):
    path, run = edge
    path.with_name("edge.toml.bak").write_text("old and open to all")
    seen, load = [], firstrun.load
    monkeypatch.setattr(firstrun, "load", lambda p, env: (seen.append(os.stat(p).st_mode & 0o777), load(p, env))[1])
    assert run("offer", "cam", "camera", "--set", f"source={SECRET}") == 0 == run("offer", "gps", "gpsd")
    assert run("use", "gps", "sim-gps") == 0
    files = {p.name: p.stat().st_mode & 0o777 for p in path.parent.iterdir()}
    assert files == {"edge.toml": 0o600, "edge.toml.bak": 0o600} and set(seen) == {0o600}
    path.chmod(0o644)  # one that a container has to read stays readable
    assert run("use", "gps", "sim-gps") == 0 and path.stat().st_mode & 0o777 == 0o644


def test_withdraw_leaves_no_secret_behind(edge, capsys):
    path, run = edge
    assert run("offer", "cam", "camera", "--set", f"source={SECRET}") == 0 == run("offer", "gps", "gpsd")
    assert "hunter2" in path.with_name("edge.toml.bak").read_text()
    assert run("withdraw", "cam", "camera") == 0
    assert not any("hunter2" in p.read_text() for p in path.parent.iterdir()) and "No backup" in capsys.readouterr().out


@pytest.mark.parametrize("given", ["Source=hunter2", "hunter2", "rtsp://ann:hunter2@h/x?a=1", "=hunter2"])
def test_a_setting_with_a_slip_is_not_repeated(given, edge, capsys):
    path, run = edge
    assert run("offer", "cam", "camera", "--set", given) == 1
    said = capsys.readouterr()
    assert "--set wants key=value" in said.err and "hunter2" not in said.err + said.out


def test_status_repeats_no_name_that_is_no_label(edge, capsys):
    path, run = edge
    path.write_text(BASE + f'[[option]]\nsensor = "cam"\nname = "{SECRET}"\ntype = "camera"\n'
                    f'[[option]]\nsensor = "cam"\nname = "ok"\ntype = "{SECRET}"\n'
                    '[[option]]\nsensor = "gps"\nname = "ok"\ntype = ["x"]\n')
    assert run("status") == 0
    said = capsys.readouterr().out
    assert "hunter2" not in said and said.count("cannot be used") == 3


@pytest.mark.parametrize("key", ["sensor", "name", "type", "id", "revision"])
def test_offer_takes_no_setting_that_makes_it_another_block(key, edge, capsys):
    path, run = edge
    assert run("offer", "gps", "gpsd", "--set", f"{key}=wx") == 1
    assert path.read_text() == BASE and f"{key} cannot be given" in capsys.readouterr().err


def test_offer_says_so_when_another_block_would_end_the_choice(edge, capsys):
    path, run = edge
    path.write_text(text := BASE + '[[option]]\nsensor = ["gps"]\nname = "x"\n')
    assert run("offer", "cam", "camera") == 1 and path.read_text() == text
    assert "sensor has no" in capsys.readouterr().err


def test_an_indented_option_is_withdrawn_and_survives_a_change_of_the_block_before_it(edge):
    path, run = edge
    block = (f'  [[ option ]]\n  sensor = "cam"\n  name = "x"\n  type = "camera"\n  masks = [\n    {WINDOW},\n  ]\n'
             '  zones = [{ name = "path", polygon = [\n    [0, 0],\n    [1, 0],\n    [1, 1]\n  ] }]\n')
    path.write_text(BASE + block + '\n[[option]]\nsensor = "gps"\nname = "gpsd"\ntype = "gpsd"\n')
    assert run("use", "wx", "sim-weather") == 0
    names = [o["name"] for o in tomllib.loads(path.read_text())["option"]]
    assert names == ["x", "gpsd"]
    assert run("withdraw", "cam", "x") == 0
    after = tomllib.loads(path.read_text())
    assert [o["name"] for o in after["option"]] == ["gpsd"] and len(after["adapter"]) == 3


@pytest.mark.parametrize("broken", ['masks = "all"', "masks = [5]", 'zones = [["x"]]', 'zones = "all"'])
def test_an_installed_camera_that_cannot_be_read_fails_alone_whatever_its_options_mask(broken, tmp_path):
    text = (BASE + OPTIONS).replace('type = "sim-vision"', 'type = "camera"\nsource = 0')
    text = text.replace(next(line for line in text.splitlines() if "door" in line), broken)
    rig = Rig(tmp_path, text)
    out = rig.tick()
    assert not offered(out) and offered(out, "gps") and len(rig.node.adapters) == 3
    cfg = config.load(str(tmp_path / "edge.toml"), {})
    assert opt.SensorOptions(cfg).installed(cfg).adapters[0] == cfg.adapters[0]  # as it is written, and it says so


@pytest.mark.parametrize("words", [("cam", SECRET), (SECRET, "camera")])
def test_withdraw_does_not_repeat_what_it_was_given(words, edge, capsys):
    path, run = edge
    assert run("withdraw", *words) == 1 and "no option of this name" in (err := capsys.readouterr().err)
    assert SECRET not in err


def test_an_exception_that_cannot_be_put_in_words_stops_no_other_sensor(tmp_path, caplog):
    class Odd(OSError):
        errno = ["a", "list"]

    from signalweave_edge.node import in_words
    assert in_words(Odd("x")) == "Odd" and in_words(ImportError("x", name=7)) == "ImportError"
    rig = Rig(tmp_path)
    rig.tick()
    rig.sensor("cam").poll = lambda now: (_ for _ in ()).throw(Odd(SECRET))
    assert any(e["sensor_id"] == "porch-gps" for e in rig.tick(400)) and SECRET not in caplog.text


@pytest.mark.parametrize("key, warned", [("mask", "masks"), ("Masks", "masks"), ("zone", "zones"), ("max_fps", None),
                                         ("masks", None)])
@pytest.mark.parametrize("head", ['[[option]]\nsensor = "cam"\nname = "side"', '[[adapter]]\nid = "side"'])
def test_a_misspelled_mask_is_told_in_the_log(head, key, warned, tmp_path, caplog):
    path = tmp_path / "edge.toml"
    path.write_text(BASE + '\n[[adapter]]\nid = "x"\ntype = "sim-gps"\nmask = 1\n')
    opt.sensors_and_options(config.load(str(path), {}))
    assert "looks like" not in caplog.text  # only a camera has them
    path.write_text(BASE + f'\n{head}\ntype = "camera"\nsource = "{SECRET}"\n{key} = []\n')
    opt.sensors_and_options(config.load(str(path), {}))
    assert ("looks like" in caplog.text) is bool(warned) and SECRET not in caplog.text
    assert not warned or f"{warned!r}" in caplog.text


def test_optional_rotation_is_loaded_only_when_requested(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "signalweave_plugins", None)
    monkeypatch.setitem(sys.modules, "signalweave_plugins.rotation", None)
    cfg = config.EdgeConfig(node_id="example", adapters=[
        {"id": "optional", "type": "sdr", "rotation": {"region": "US"}, "source": "synthetic"},
        {"id": "standard", "type": "sdr", "source": "synthetic"},
    ])
    with pytest.raises(ImportError):
        config.build_adapters(cfg)
    unavailable, standard = config.build_adapters(cfg, strict=False)
    assert isinstance(unavailable, config.UnusableAdapter)
    assert not unavailable.capabilities().event_types
    assert standard.synthetic and standard.adapter_name == "spectrum"
    assert standard.poll(T0)[0].event_type == "rf.band_power"
    standard.stop()
