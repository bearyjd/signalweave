"""Another prepared camera is chosen (ADR-0031) while the view of the former one is checked (ADR-0035): nothing that was
learned or said of one counts for the other. From the node to core, with made-up pictures and no camera."""
import json
from datetime import timedelta

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

import view_scenes as vs
from coverage_site import VEHICLES, Site, at
from signalweave_adapter_vision import camera
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_core import CoreService, advisories, cameras
from signalweave_core.coverage import Scope, coverage
from signalweave_edge import config
from test_sensor_options import T0, Rig
from test_view_notes import camera as watched_camera
from test_view_notes import say

HERE, THERE = vs.look(vs.world(1)), vs.look(vs.world(1), 0.1)
SQUARE = "[[0, 0], [1, 0], [1, 1], [0, 1]]"
TOML = f"""
[node]
id = "porch"
[privacy]
masked_zones = []
[[adapter]]
type = "camera"
id = "cam"
source = "/dev/fake0"
view_checks = ["blocked", "moved"]
zones = [{{ name = "path", polygon = {SQUARE} }}]
[[option]]
sensor = "cam"
name = "front"
type = "camera"
source = "/dev/fake1"
view_checks = ["blocked", "moved"]
masks = [{{ name = "window", polygon = [[0, 0], [0.2, 0], [0.2, 0.4], [0, 0.4]] }}]
zones = [{{ name = "drive", polygon = {SQUARE} }}]
[[option]]
sensor = "cam"
name = "plain"
type = "camera"
source = "/dev/fake2"
[[option]]
sensor = "cam"
name = "simulated"
type = "sim-vision"
"""


class Cars:
    def detect(self, frame):
        return []


class Fake(CameraAdapter):
    """A camera whose pictures are given by hand."""

    def __init__(self, *a):
        super().__init__(*a, detector=Cars())

    def _advance(self, now):
        pass


@pytest.fixture
def rig(tmp_path, monkeypatch):
    registry = config._registry()
    monkeypatch.setattr(config, "_registry", lambda: {**registry, "camera": Fake})
    clock = [5000.0]
    monkeypatch.setattr(camera.time, "monotonic", lambda: clock[0])

    class Both:
        def __init__(self):
            self.edge, self.core = Rig(tmp_path, TOML), CoreService(node_rate=0)
            self.sent = []

        def take(self, events):
            for e in events:
                assert self.core.ingest(json.dumps(e), self.edge.now) in ("accepted", "duplicate"), e
            self.sent += events
            return events

        def minutes(self, picture, count):
            for _ in range(count):
                for _ in range(60):
                    clock[0] += 1
                    if isinstance(self.cam, CameraAdapter):
                        self.cam._process(picture, self.edge.now)
                self.take(self.edge.tick(60))
            cameras.update(self.core, self.edge.now)
            return self.said()

        def choose(self, name):
            result, reason, out = self.edge.choose("cam", name)
            assert (result, reason) == ("applied", None)
            self.at = self.edge.now
            self.take(out)

        @property
        def cam(self):
            return self.edge.sensor("cam")

        def said(self):
            return [e["metadata"]["view"] for e in self.sent if e["event_type"] == "sensor.view"]

        def notes(self):
            return coverage(self.core, T0, self.edge.now, self.edge.now, Scope(VEHICLES)).notes

        def taken(self):
            got = coverage(self.core, T0, self.edge.now, self.edge.now, Scope(VEHICLES)).as_json()
            return [c for c in got["changes"] if c["what"] == "view_taken"]

        def advised(self):
            return [a["cause"] for a in advisories.views(self.core, set(), set(), self.edge.now)]
    b = Both()
    yield b
    b.core.close()


def test_the_new_camera_learns_anew_and_never_compares_with_the_outline_of_the_former(rig):
    assert rig.minutes(HERE, 12)[-1] == "ok"
    former = rig.cam
    learned = former._view._reference
    rig.choose("front")
    assert rig.cam is not former and rig.cam._view._reference is None and former._view._reference is None
    assert not np.shares_memory(learned.edges, rig.cam._view._sum + 0.0)
    n = len(rig.said())
    assert rig.minutes(THERE, 25)[n:] == ["learning", "ok"], "another view is no move"
    assert [z.name for z in rig.cam.masks] == ["window"]
    before = rig.cam._view
    rig.choose("installed")
    assert rig.cam._view is not before and [z.name for z in rig.cam.masks] == ["window"]
    n = len(rig.said())
    assert rig.minutes(HERE, 12)[n:] == ["learning", "ok"]
    assert rig.taken() == []


@pytest.mark.parametrize("to", ["front", "plain", "simulated"])
def test_a_block_ends_with_the_camera_of_which_it_was_said(rig, to):
    rig.minutes(HERE, 12)
    rig.minutes(vs.covered(), 21)
    assert rig.advised() == ["view_blocked"] and [n.what for n in rig.notes()] == ["blocked"]
    rig.choose(to)
    assert rig.advised() == [], "at once"
    n = len(rig.said())
    rig.minutes(HERE, 20)
    assert set(rig.said()[n:]) == ({"learning", "ok"} if to == "front" else set())
    (note,) = rig.notes()
    assert note.what == "blocked" and rig.at - timedelta(minutes=6) <= note.end <= rig.at, (note.end, rig.at)
    assert rig.advised() == []
    rig.choose("installed")
    assert rig.advised() == [], "back again, it has said nothing yet"
    n = len(rig.said())
    rig.minutes(HERE, 12)
    assert rig.said()[n:] == ["learning", "ok"] and rig.advised() == [] and len(rig.notes()) == 1


def test_a_move_of_the_former_camera_is_not_taken_as_right_by_the_new_one(rig):
    rig.minutes(HERE, 12)
    assert rig.minutes(THERE, 15)[-1] == "moved" and rig.advised() == ["view_moved"]
    rig.choose("front")
    rig.minutes(HERE, 14)
    assert rig.said()[-1] == "ok" and rig.taken() == [] and rig.advised() == []
    assert [c["what"] for c in coverage(rig.core, T0, rig.edge.now, rig.edge.now, Scope(VEHICLES)).as_json()["changes"]
            if c["what"] == "choice"] == ["choice"]


def test_zones_of_a_choice_that_are_set_at_the_swap_are_no_word_of_a_person(rig):
    rig.choose("front")
    rig.minutes(HERE, 12)
    rig.take(rig.edge.tick(zones={"porch-cam": [{"name": "gate", "polygon": json.loads(SQUARE)}]}))
    rig.choose("installed")
    rig.choose("front")
    assert [z.name for z in rig.cam.tracker.zones] == ["gate"]
    assert rig.cam._view._learned == "start" and rig.cam._view._accept is False


# -- in core alone -----------------------------------------------------------------------------------------------------
@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


def offered(site, when, chosen, **kw):
    for name in ("installed", "front"):
        site.put("sensor.option", when, {"option": name, "adapter": "camera", "synthetic": False,
                                         "chosen": name == chosen, "fallback": False}, **kw)


def test_the_advisory_goes_by_the_choice_at_the_time_of_the_report(site):
    watched_camera(site)
    for h, name in ((22, "front"), (23, "front"), (23.6, "installed")):
        site.describe(h, "Drive")
        offered(site, h, name)
    say(site, 23.5, "blocked", 20)
    assert not advisories.views(site.core, set(), set(), at(24))
    say(site, 23.7, "blocked", 0)
    assert [a["cause"] for a in advisories.views(site.core, set(), set(), at(24))] == ["view_blocked"]


def test_a_description_whose_choice_is_still_on_its_way_ends_no_advisory(site):
    watched_camera(site)
    site.describe(23, "Drive")
    offered(site, 23, "front")
    say(site, 23.5, "moved", 20)

    def advised(when):
        return [a["cause"] for a in advisories.views(site.core, set(), set(), at(when))]
    s = 1 / 3600
    site.describe(23.6, "Drive")
    assert advised(23.6 + 5 * s) == ["view_moved"]
    site.put("sensor.option", 23.6, {"option": "installed", "adapter": "camera", "synthetic": False, "chosen": False,
                                     "fallback": False})
    assert advised(23.6 + 5 * s) == ["view_moved"], "a part of the list"
    assert advised(23.6 + 90 * s) == [], "no more is expected: there is no choice any more"
    site.put("sensor.option", 23.6, {"option": "front", "adapter": "camera", "synthetic": False, "chosen": True,
                                     "fallback": False})
    assert advised(23.6 + 90 * s) == ["view_moved"]


def causes(site, when):
    return [a["cause"] for a in advisories.views(site.core, set(), set(), at(when))]


def test_the_chosen_one_counts_wherever_it_is_in_the_list(site):
    watched_camera(site)
    site.describe(23, "Drive")
    offered(site, 23, "front")
    say(site, 23.5, "moved", 20)
    site.describe(23.6, "Drive")
    offered(site, 23.6, "installed")  # the first of the two
    assert causes(site, 23.7) == []
    say(site, 23.8, "moved", 20)
    site.describe(23.9, "Drive")
    for name in ("front", "installed"):  # and the last
        site.put("sensor.option", 23.9, {"option": name, "adapter": "camera", "synthetic": False,
                                         "chosen": name == "installed", "fallback": False})
    assert causes(site, 24) == ["view_moved"]
    say(site, 24.1, "moved", 20)
    site.describe(24.2, "Drive")
    offered(site, 24.2, "front")
    say(site, 24.3, "moved", 20)
    site.describe(24.4, "Drive")
    for name in ("front", "installed"):  # the chosen one first, and then another
        site.put("sensor.option", 24.4, {"option": name, "adapter": "camera", "synthetic": False,
                                         "chosen": name == "front", "fallback": False})
    assert causes(site, 24.4 + 5 / 3600) == causes(site, 24.5) == ["view_moved"]


def test_a_description_is_whole_a_minute_after_its_last_part_came(site):
    watched_camera(site)
    site.describe(23, "Drive")
    offered(site, 23, "front")
    say(site, 23.5, "moved", 20)
    sent = at(23) + timedelta(minutes=36)
    site.put("sensor.adapter", sent, {"adapter": "vision", "version": "1.0", "synthetic": False,
                                      "vision_events": True, "vehicle_events": True}, came=sent)
    assert causes(site, sent + timedelta(seconds=59)) == ["view_moved"]
    assert causes(site, sent + timedelta(seconds=60)) == []


def test_a_description_of_the_moment_of_the_report_is_of_the_same_camera(site):
    watched_camera(site)
    for h, name in ((23, "front"), (23.5, "installed"), (23.6, "installed")):
        site.describe(h, "Drive")
        offered(site, h, name)
    say(site, 23.5, "blocked", 0)
    assert causes(site, 23.7) == ["view_blocked"]


def test_a_start_counts_from_the_very_moment_after_the_report(site):
    watched_camera(site)
    second = at(23.5)
    say(site, second, "blocked", 0)
    site.health(second, started=True)
    assert causes(site, 23.6) == ["view_blocked"], "both in one round of the node: the one that started says it"
    site.health(second + timedelta(seconds=0.5), started=True)
    assert causes(site, 23.6) == []


def test_a_simulated_camera_ends_the_advisory_before_its_choice_has_come(site):
    watched_camera(site)
    say(site, 23.5, "moved", 20)
    site.describe(23.6, "Drive", synthetic=True)
    assert not advisories.views(site.core, set(), set(), at(23.6 + 5 / 3600))


def test_a_camera_that_is_switched_on_again_while_it_is_blocked_leaves_a_word_of_it(rig):
    rig.minutes(HERE, 12)
    rig.minutes(vs.covered(), 21)
    assert rig.advised() == ["view_blocked"]
    for on in (False, True):
        rig.take(rig.edge.tick(adapters={"porch-cam": {"enabled": on}}))
    assert rig.advised() == []
    rig.minutes(THERE, 14)
    assert rig.said()[-1] == "ok" and rig.advised() == [] and len(rig.taken()) == 1


def test_the_choice_alone_ends_the_note_if_the_report_of_the_start_was_lost(site):
    site.beats(0, 8)
    for h, name in ((0, "front"), (5, "installed")):  # in the order in which they come
        site.describe(h, "Drive")
        offered(site, h, name)
        site.look(h + 0.1)
    say(site, 4.8, "blocked", 30)
    (note,) = site.ask(0, 8).notes
    assert (note.what, note.start, note.end) == ("blocked", at(4.3), at(5))


def test_an_hourly_list_that_says_the_same_changes_no_advisory(site):
    watched_camera(site)
    for h in (22, 23, 23.6):
        site.describe(h, "Drive")
        offered(site, h, "front")
    say(site, 23.5, "moved", 20)
    assert [a["cause"] for a in advisories.views(site.core, set(), set(), at(24))] == ["view_moved"]


def test_a_view_report_is_neither_a_sign_of_life_in_the_list_nor_in_the_strip(site):
    from signalweave_core.nodecare import _NODE_ONLY
    from signalweave_core.service import NO_READING, OPERATING_TYPES, SUPERVISOR_TYPES
    assert "sensor.view" not in SUPERVISOR_TYPES and "sensor.view" not in OPERATING_TYPES
    assert "'sensor.view'" in NO_READING and "sensor.view" in _NODE_ONLY
    assert set(_NODE_ONLY) == {*SUPERVISOR_TYPES, "sensor.view"} and all(repr(t) in NO_READING for t in _NODE_ONLY)
