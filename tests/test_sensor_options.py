"""Prepared settings of a sensor, chosen by name in the dashboard (ADR-0031): the node, the core and the API. The "real"
sensors here are stand-ins made by the test: nothing opens a device."""
import json
import logging
import os
import tomllib
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core import mqtt_ingest as mi
from signalweave_core.attention import Attention
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool, config, firstrun
from signalweave_edge import options as opt
from signalweave_edge.remote import RemoteControl, RemoteState
from signalweave_events import format_ts
from signalweave_events.commands import open_command, sign, validate_settings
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


class Guard:
    backoff_s = 0

    def __init__(self, prior):
        self.prior = prior

    def recent(self, now):
        return self.prior


class Rig:
    """A node as main.py makes it, from the text of edge.toml, with its state in `path`."""

    def __init__(self, path, text=BASE + OPTIONS, prior=0, remote=True):
        self.path, self.mono, self.clock = path, 0.0, 0
        (path / "edge.toml").write_text(text)
        cfg = config.load(str(path / "edge.toml"), {})
        rc = RemoteControl(KEY, RemoteState(str(path / "remote.json"))) if remote else None
        options = opt.SensorOptions(cfg, monotonic=lambda: self.mono) if rc and cfg.options else None
        adapters = config.build_adapters(options.installed(cfg) if options else cfg, strict=False)
        self.t = MemoryTransport()
        self.node = EdgeNode("porch", adapters, PrivacyFilter(PrivacyPolicy(
            cfg.profile, frozenset(cfg.masked_zones)), "porch"), Spool(), self.t, heartbeat_s=300, remote=rc,
            command_clock=lambda: self.now, options=options, guard=Guard(prior))
        self.node.start()

    @property
    def now(self):
        return T0 + timedelta(seconds=self.clock)

    def tick(self, seconds=10, **settings):
        self.clock += seconds
        self.mono += seconds
        if settings:
            seq = self.node.remote.state.last_seq + 1
            self.t.commands.append(sign(KEY, {"v": 1, "id": "c" * 32, "node": "porch", "seq": seq, "set": settings,
                                              "expires": format_ts(self.now + timedelta(hours=1))}))
        before = len(self.t.log)
        self.node.tick(self.now)
        return [json.loads(p) for _, p in self.t.log[before:]]

    def choose(self, sensor, name):
        out = self.tick(options={f"porch-{sensor}": name})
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
    core.queue_command("porch", {"options": {"porch-cam": "front"}}, T0, "ann")
    mi.publish_commands(core, tmp_path, lambda t, p: sent.append(p), T0 + timedelta(seconds=2))
    assert open_command(KEY, sent[0], "porch")[0]["set"] == {"options": {"porch-cam": "front"}}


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
    assert set(offered(rig.tick())) == {"installed", "ok"}
    assert len(rig.node.adapters) == 3 and "left out" in caplog.text or "not offered" in caplog.text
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
    assert (opt.MAX_OPTIONS, opt.TRIED_S, opt.FALLBACK_STARTS) == (8, 300.0, 3)
    assert opt.FRAME["polygon"] == [[0, 0], [1, 0], [1, 1], [0, 1]]


def test_a_sensor_has_eight_options_at_most_and_each_name_once(tmp_path):
    more = "".join(f'\n[[option]]\nsensor = "cam"\nname = "c{i}"\ntype = "camera"\nsource = {i}\n' for i in range(9))
    assert set(offered(Rig(tmp_path, BASE + more).tick())) == {"installed", *(f"c{i}" for i in range(8))}
    twice = '\n[[option]]\nsensor = "cam"\nname = "c0"\ntype = "camera"\nsource = 5\n'
    rig = Rig(tmp_path, BASE + more[:more.index("c1")].rpartition("[[option]]")[0] + twice)
    rig.choose("cam", "c0")
    assert rig.sensor("cam").config["source"] == 0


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
        rig.tick(options={"porch-gps": "gpsd"}, zones={"porch-cam": [{"name": "lawn", "polygon": SQUARE}]})
    again = Rig(tmp_path)
    assert again.sensor("gps").synthetic is False and "lawn" in [z[0] for z in again.sensor("cam").describe_zones()]


def test_a_forgotten_node_offers_nothing(tmp_path):
    core, rig = CoreService(":memory:"), Rig(tmp_path)
    for e in rig.tick():
        core.ingest(json.dumps(e), rig.now)
    assert core.sensor_options()
    Attention(core).forget("porch", rig.now + timedelta(hours=2), "ann")
    assert core.sensor_options() == {}
