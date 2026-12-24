"""A camera that is blocked, in the dark or was moved (ADR-0035). Made-up pictures only: no camera was asked."""
import copy
import json
import logging
import re
from datetime import timedelta
from functools import cache

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

import view_scenes as vs
from coverage_site import T0, M, Site
from signalweave_adapter_vision import camera, view
from signalweave_adapter_vision.camera import CameraAdapter
from signalweave_adapter_vision.view import FAR, View, _Lasting, match
from signalweave_adapter_vision.zones import Zone
from signalweave_core import CoreService, advisories
from signalweave_core.coverage import Scope, coverage
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events.privacy import EVENT_TYPES, violation

MASKS = [Zone("neighbour", ((0, 0), (0.25, 0), (0.25, 0.6), (0, 0.6))),
         Zone("street", ((0.7, 0.7), (1, 0.7), (1, 1), (0.7, 1)))]
ALL = ((0, 0), (1, 0), (1, 1), (0, 1))
BOTH = ("blocked", "moved")
world = cache(vs.world)
SEEDS = (1, 2, 3)


def shots(picture, sigma=2.0, count=4, seed=5):
    """The same picture with the noise of a sensor, a few times: enough, and quick."""
    rng = np.random.default_rng(seed)
    return [vs.noisy(picture, rng, sigma) for _ in range(count)]


class Watch:
    """The check with a clock of its own, one look a second."""

    def __init__(self, *checks, hidden=()):
        self.view, self.now, self.hidden = View(checks or BOTH), 1000.0, list(hidden)
        self.said = []  # (minute, view) of each change
        see, seen = self.view._see, {}  # each picture is made small once: the tests show the same few for hours

        def once(picture, hidden):
            if id(picture) not in seen:
                seen[id(picture)] = picture, see(picture, hidden)  # the picture too, so that its id stays its own
            return seen[id(picture)][1]
        self.view._see = once

    def look(self, pictures, seconds):
        for i in range(round(seconds)):
            self.view.sample(pictures[i % len(pictures)], self.hidden, self.now)
            if not self.said or self.said[-1][1] != self.view.said[0]:
                self.said.append((round((self.now - 1000) / 60, 1), self.view.said[0]))
            self.now += 1
        return self.view.said[0]

    def lasted(self):
        return self.now - self.view.said[1]

    def learned(self, picture):
        """After ten minutes of it. Each view is learned once, and its state copied for the tests that begin with it."""
        key = picture.tobytes(), self.view.checks, tuple(z.name for z in self.hidden)
        own = {name: getattr(self.view, name) for name in ("_telling", "_see")}
        if key not in LEARNED:
            assert self.look(shots(picture), 600) == "ok"
            self.view.told()
            LEARNED[key] = {k: v for k, v in vars(self.view).items() if k not in own}, self.now
        state, self.now = LEARNED[key]
        vars(self.view).update(copy.deepcopy(state))
        self.said = []
        return self


LEARNED = {}


# -- false alarms ----------------------------------------------------------------------------------------------------
STILL = {  # what a camera that nobody touched may see for an hour or more
    "the light is switched off, but for a tenth": lambda p, s: shots(vs.dimmed(p, 0.12), 5),
    "dusk": lambda p, s: shots(vs.dimmed(p, 0.25), 4),
    "infrared at night": lambda p, s: shots(vs.infrared(p), 5),
    "infrared and other cars": lambda p, s: shots(vs.infrared(vs.with_cars(p, s + 9)), 5),
    "other cars are parked": lambda p, s: shots(vs.with_cars(p, s + 50)),
    "half of it in shade": lambda p, s: shots(vs.shaded(p)),
    "snow falls": lambda p, s: [vs.falling(p, s * 100 + k) for k in range(20)],
    "rain falls": lambda p, s: [vs.falling(p, s * 100 + k, snow=False) for k in range(20)],
    "half-strength fog": lambda p, s: shots(vs.fogged(p, 0.5)),
    "slightly out of focus": lambda p, s: shots(vs.blurred(p, 4)),
    "snow has settled": lambda p, s: shots(vs.snowed(p)),
}


@pytest.mark.parametrize("hidden", [(), MASKS], ids=["no mask", "masks"])
@pytest.mark.parametrize("what", STILL)
def test_a_camera_that_nobody_touched_is_fine(what, hidden):
    for seed in SEEDS:
        picture = vs.look(world(seed))
        w = Watch(hidden=hidden).learned(picture)
        w.look(STILL[what](picture, seed), 12 * 60)
        assert w.said == [(10.0, "ok")], (seed, w.said)
        assert w.view._unlike == 0 and not w.view._blocked._yes, "nor would it be after an hour"


def test_the_light_goes_on_and_off_every_few_seconds():
    picture = vs.look(world(1))
    w = Watch().learned(picture)
    w.look([*shots(picture), *shots(vs.dimmed(picture, 0.2), count=5)], 1800)
    assert w.said == [(10.0, "ok")]


def test_a_whole_day_from_dawn_to_a_black_night_and_the_next_dawn():
    """An hour from light to dark and back, by small steps. Only the black part is told, and it is no move."""
    picture = vs.look(world(2))
    w = Watch().learned(picture)
    down = [1 - k / 60 for k in range(61)]
    for share in down:
        w.look(shots(vs.dimmed(picture, share), 3, count=2), 60)
    w.look(shots(vs.dimmed(picture, 0.0), 3), 3600)
    for share in reversed(down):
        w.look(shots(vs.dimmed(picture, share), 3, count=2), 60)
    w.look(shots(picture), 1200)
    assert [v for _, v in w.said] == ["ok", "dark", "ok"]


def test_headlights_in_a_black_night_do_not_end_the_dark_and_are_no_block():
    picture, black = vs.look(world(1)), vs.dimmed(vs.look(world(1)), 0.03)
    w = Watch().learned(picture)
    night, lamps = shots(black, 3), [vs.headlights(picture, x) for x in (0.2, 0.4, 0.6, 0.8)]
    for _ in range(40):  # a car every minute, five seconds long
        w.look(night, 55)
        w.look(lamps, 5)
    assert [v for _, v in w.said] == ["ok", "dark"]


def test_a_car_that_stands_with_its_lamps_on_for_a_while_is_not_blocked():
    picture = vs.look(world(1))
    w = Watch().learned(picture)
    w.look([vs.headlights(picture)], 5 * 60)
    assert w.look(shots(picture), 300) == "ok" and [v for _, v in w.said] == ["ok"]


def test_people_close_to_the_camera_who_come_and_go():
    picture = vs.look(world(3))
    w = Watch().learned(picture)
    near = [vs.person(picture, x, 0.8) for x in (0.0, 0.1, 0.2)]
    for _ in range(20):  # most of the picture for two minutes of every four
        w.look(near, 120)
        w.look(shots(picture), 120)
    assert [v for _, v in w.said] == ["ok"]


def test_something_before_the_lens_for_nine_minutes_is_not_told():
    picture = vs.look(world(1))
    w = Watch().learned(picture)
    w.look(shots(vs.covered()), 9 * 60)
    w.look(shots(picture), 9 * 60)
    w.look(shots(vs.covered()), 9 * 60)
    assert [v for _, v in w.said] == ["ok"]


def test_the_picture_shakes_by_a_cell():
    of = world(1)
    w = Watch().learned(vs.look(of))
    w.look([vs.look(of, right=x, down=y) for x, y in ((0, 0), (0.006, 0), (-0.006, 0.003), (0, -0.005))], 1800)
    assert [v for _, v in w.said] == ["ok"]


def test_a_season_that_changes_the_scene_bit_by_bit_is_followed(monkeypatch):
    """A sixteenth of the picture becomes another one every 20 hours. All at once, that is another view."""
    a, b = vs.look(world(1)), vs.look(world(12))
    at_once = Watch("moved").learned(a)
    at_once.look(shots(b), 75 * 60)
    assert at_once.said[-1][1] == "other_view"
    monkeypatch.setattr(view, "MIX_EVERY", 1)  # so that a minute stands for an hour
    w, part = Watch("moved").learned(a), a.copy()
    for k in range(16):
        y, x = divmod(k * 7 % 16, 4)
        part[y * 90:(y + 1) * 90, x * 160:(x + 1) * 160] = b[y * 90:(y + 1) * 90, x * 160:(x + 1) * 160]
        w.look(shots(part, count=2), 20 * 60)
    assert w.said == [(10.0, "ok")]


# -- what is found ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("hidden", [(), MASKS], ids=["no mask", "masks"])
@pytest.mark.parametrize("cover", [
    lambda p: vs.covered(60), lambda p: vs.covered(20), lambda p: vs.covered(200), lambda p: vs.fogged(p, 0.88)],
    ids=["grey", "nearly black", "white", "thick fog"])
def test_a_covered_camera_is_told_after_ten_minutes_and_its_end_after_two(cover, hidden):
    for seed in SEEDS:
        picture = vs.look(world(seed))
        w = Watch(hidden=hidden).learned(picture)
        w.look(shots(cover(picture)), 599)
        assert w.said == [(10.0, "ok")]
        assert w.look(shots(cover(picture)), 1) == "blocked" and w.lasted() == 600
        w.look(shots(picture), 119)
        assert w.view.said[0] == "blocked"
        assert w.look(shots(picture), 1) == "ok" and w.lasted() == 120


def test_a_black_picture_is_dark_and_not_blocked():
    picture = vs.look(world(1))
    w = Watch().learned(picture)
    assert w.look(shots(np.zeros_like(picture), 2), 599) == "ok"
    assert w.look(shots(np.zeros_like(picture), 2), 1) == "dark" and w.lasted() == 600
    assert w.look(shots(picture), 119) == "dark" and w.look(shots(picture), 1) == "ok"


def test_a_camera_covered_by_day_is_blocked_again_after_a_black_night():
    picture = vs.look(world(1))
    w = Watch().learned(picture)
    w.look(shots(vs.covered()), 900)
    w.look(shots(np.zeros_like(picture), 2), 1200)
    w.look(shots(vs.covered()), 200)
    assert [v for _, v in w.said] == ["ok", "blocked", "dark", "blocked"]
    assert w.lasted() == 200  # and not since the day: the night between was dark


@pytest.mark.parametrize("hidden", [(), MASKS], ids=["no mask", "masks"])
@pytest.mark.parametrize("right,down,then", [
    (0.02, 0, "same"), (0, 0.02, "same"), (0.05, 0, "same"), (-0.1, 0.03, "same"), (0.2, 0, "same"),
    (0.1, 0, "dusk"), (0.1, 0, "infrared"), (0, 0, "same")])
def test_a_camera_that_was_moved(right, down, then, hidden):
    for seed in SEEDS:
        w = Watch(hidden=hidden).learned(vs.look(world(seed)))
        turned = vs.look(world(seed), right, down)
        turned = {"same": turned, "dusk": vs.dimmed(vs.with_cars(turned, seed + 9), 0.25),
                  "infrared": vs.infrared(turned)}[then]
        w.look(shots(turned, 4), 11 * 60)
        if not (right or down):
            assert w.said == [(10.0, "ok")]
            continue
        assert [v for _, v in w.said] == ["ok", "moved"] and 540 <= w.lasted() <= 660, (seed, w.said)
        w.look(shots(vs.look(world(seed))), 4 * 60)
        assert w.said[-1][1] == "ok" and w.lasted() <= 240, "somebody turned it back"


@pytest.mark.parametrize("how", [{"turn": 5}, {"zoom": 1.1}, {"right": 0.6}])
def test_a_view_that_matches_nowhere_is_told_after_an_hour(how):
    for seed in SEEDS[1:]:
        w = Watch().learned(vs.look(world(seed)))
        w.look(shots(vs.look(world(seed), **how)), 59 * 60)
        assert [v for _, v in w.said] == ["ok"]
        assert w.look(shots(vs.look(world(seed), **how)), 120) == "other_view" and w.lasted() >= 3540
        assert w.look(shots(vs.look(world(seed))), 240) == "ok"


def test_another_view_in_other_light_is_told_only_after_a_day(monkeypatch):
    """So that a night in which nothing can be recognised is no move."""
    assert view.UNLIKE_ANY_LIGHT == 24 * 60
    monkeypatch.setattr(view, "UNLIKE_ANY_LIGHT", 100)
    w = Watch("moved").learned(vs.look(world(2)))
    strange = shots(vs.dimmed(vs.look(world(20)), 0.4))
    w.look(strange, 99 * 60)
    assert [v for _, v in w.said] == ["ok"]
    assert w.look(strange, 60) == "other_view" and w.lasted() == 99 * 60 + 1


def test_each_check_can_be_on_alone():
    of = world(1)
    only = {}
    for check in BOTH:
        w = Watch(check).learned(vs.look(of))
        w.look(shots(vs.covered()), 660)
        w.look(shots(vs.look(of)), 300)
        w.look(shots(vs.look(of, 0.1)), 780)
        only[check] = [v for _, v in w.said]
    assert only == {"blocked": ["ok", "blocked", "ok"], "moved": ["ok", "not_checked", "ok", "moved"]}


TURNED_UP = [(1, 0, -0.5), (2, 0, -0.5), (3, 0, -0.5), (1, 0.6, -0.4), (2, 0.6, -0.4), (3, 0.6, -0.4), (2, 0, -0.35),
             (3, 0, -0.35)]


@pytest.mark.parametrize("seed,right,down", TURNED_UP)
def test_a_camera_that_was_turned_to_a_plainer_view_is_called_blocked_until_it_learns_anew(seed, right, down):
    """Nothing tells it from a cover, so the advisory names the masks, and what ends it."""
    plain = shots(vs.look(world(seed), right, down))
    w = Watch().learned(vs.look(world(seed)))
    assert w.look(plain, 700) == "blocked" and w.lasted() == 700
    w.view.accept()
    assert w.look(plain, 700) == "blocked", "saving the zones does not end it"
    w = Watch()  # switched off and on
    w.look(plain, 700)
    assert "blocked" not in [v for _, v in w.said]
    text = " ".join(advisories.VIEW_BLOCKED)
    assert text.index("privacy masks") < text.index("clean the lens")
    assert "switch the camera off and on" in text and "saving zones does not end this" in text


def test_with_only_moved_on_nothing_is_called_fine_that_could_not_be_compared():
    of = world(1)
    w = Watch("moved").learned(vs.look(of))
    assert w.look(shots(vs.covered()), 599) == "ok"
    assert w.look(shots(vs.covered()), 1) == "not_checked" and w.lasted() == 600
    w.view.accept()
    assert w.look(shots(vs.covered()), 60) == "not_checked"
    assert w.look(shots(vs.look(of)), 119) == "not_checked"
    assert w.look(shots(vs.look(of)), 1) == "ok" and w.lasted() == 120


# -- a fault, and a time in which nobody could tell -------------------------------------------------------------------
NIGHT = np.zeros((360, 640, 3), np.uint8)


def test_a_move_that_was_undone_in_the_dark_is_not_told_for_the_night():
    here, there = shots(vs.look(world(1))), shots(vs.look(world(1), 0.1))
    w = Watch().learned(vs.look(world(1)))
    w.look(there, 20 * 60)
    dark_from = w.now
    assert w.look([NIGHT], 300 * 60) == "dark" and w.view.said[1] == dark_from
    light = w.now
    w.look(here, 125)
    assert w.view.said[:2] in (("moved", light), ("ok", light)), "of the night only that it was dark"
    assert w.look(here, 180) == "ok" and light <= w.view.said[1] <= light + 180


def test_ten_minutes_are_in_a_row_and_not_the_two_sides_of_a_night():
    here = shots(vs.look(world(1)))
    w = Watch().learned(vs.look(world(1)))
    w.look(shots(vs.covered()), 9 * 60)
    w.look([NIGHT], 300 * 60)
    light = w.now
    assert w.look(shots(vs.covered()), 4 * 60) == "ok" and w.view.said[1] == light
    assert w.look(shots(vs.covered()), 6 * 60) == "blocked" and w.view.said[1] == light
    assert w.look(here, 240) == "ok"


def test_a_move_that_was_half_seen_begins_again_after_a_cover():
    here, there = shots(vs.look(world(1))), shots(vs.look(world(1), 0.1))
    w = Watch().learned(vs.look(world(1)))
    w.look(there, 9 * 60)
    w.look(shots(vs.covered()), 60 * 60)
    assert w.look(there, 5 * 60) == "ok"
    assert w.look(there, 6 * 60) == "moved" and w.lasted() <= 11 * 60
    assert w.look(here, 240) == "ok"


def test_a_cover_over_a_moved_camera_keeps_its_own_time():
    there = shots(vs.look(world(1), 0.1))
    w = Watch().learned(vs.look(world(1)))
    w.look(there, 15 * 60)
    covered = w.now
    assert w.look(shots(vs.covered()), 105 * 60) == "blocked" and w.view.said[1] == covered
    open_again = w.now
    assert w.look(there, 5 * 60) == "moved" and w.view.said[1] == open_again


# -- learning --------------------------------------------------------------------------------------------------------
def test_it_learns_for_ten_minutes_and_says_so_once():
    w = Watch()
    w.look(shots(vs.look(world(1))), 599)
    assert w.view.said[0] == "learning" and w.view.said[2] is None
    w.look(shots(vs.look(world(1))), 1)
    assert w.view.said[0] == "ok" and w.view.said[2] == "start"
    w.view.told()
    assert w.view.said[2] is None
    w.look(shots(vs.look(world(1))), 5)
    assert w.view.said[2] is None


def test_a_camera_that_is_still_being_turned_into_place_is_not_learned():
    w = Watch()
    for k in range(8):
        w.look(shots(vs.look(world(1), 0.05 * k)), 120)
    assert w.said == [(0.0, "learning")]
    w.look(shots(vs.look(world(1), 0.35)), 600)
    assert w.view.said[0] == "ok"
    w.look(shots(vs.look(world(1), 0.35)), 900)
    assert w.view.said[0] == "ok"


@pytest.mark.parametrize("picture,hidden,told", [
    (np.full((360, 640, 3), 120, np.uint8), [], "not_checked"), (vs.covered(), [], "not_checked"),
    (np.zeros((360, 640, 3), np.uint8), [], "dark"),
    (vs.look(world(1)), [Zone("most", ((0, 0), (0.7, 0), (0.7, 1), (0, 1)))], "not_checked"),
    (vs.look(world(1)), [Zone("all", ALL)], "not_checked")], ids=["flat", "covered", "black", "masked", "all masked"])
@pytest.mark.filterwarnings("error")
def test_what_cannot_be_judged_is_never_called_fine(picture, hidden, told):
    w = Watch(hidden=hidden)
    w.look(shots(picture, 1), 1500)
    assert w.view.said[0] == told and "ok" not in [v for _, v in w.said]


def test_a_person_accepts_the_new_view():
    of = world(1)
    w = Watch().learned(vs.look(of))
    moved = shots(vs.look(of, 0.1))
    w.look(moved, 660)
    w.view.accept()
    assert w.look(moved, 1) == "learning"
    assert w.look(moved, 600) == "ok" and w.view.said[2] == "person"
    w.look(shots(vs.look(of)), 720)
    assert w.view.said[0] == "moved", "now the old place is the wrong one"


def test_a_blocked_view_is_not_accepted():
    w = Watch().learned(vs.look(world(1)))
    w.look(shots(vs.covered()), 660)
    w.view.accept()
    assert w.look(shots(vs.covered()), 700) == "blocked"
    assert w.look(shots(vs.look(world(1))), 200) == "ok" and w.view.said[2] is None


def test_the_reference_follows_only_the_view_that_it_matches():
    of = world(1)
    w = Watch().learned(vs.look(of))
    before = w.view._reference
    w.look(shots(vs.look(of, 0.1), count=2), 3700)
    w.look(shots(vs.covered(), count=2), 3700)
    assert w.view._reference is before
    w.look(shots(vs.with_cars(vs.look(of), 4), count=2), 3700)
    now = w.view._reference
    assert now is not before and np.abs(now.edges - before.edges).max() < 0.2 * before.edges.max()


# -- masks -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("scene", ["fine", "moved", "covered"])
def test_what_happens_in_a_hidden_place_changes_no_answer_and_no_number(scene):
    """Neither in it nor beside it: every number that the check holds is the same, whatever goes on there."""
    held, rng = [], np.random.default_rng(3)
    first = vs.look(world(1))
    then = {"fine": first, "moved": vs.look(world(1), 0.1), "covered": vs.covered()}[scene]
    noise = rng.integers(0, 255, (360, 640, 3), dtype=np.uint8)
    inside = np.zeros((360, 640), bool)
    inside[:216, :160] = inside[252:, 448:] = True
    for busy in (False, True):
        w = Watch(hidden=MASKS)
        for picture, seconds in ((first, 600), (then, 700)):
            p = picture.copy()
            if busy:
                p[inside] = noise[inside]
            w.look([p], seconds)
        held.append((w.said, w.view._reference.edges, w.view._reference.light, w.view._sum, w.view._light))
    assert held[0][0] == held[1][0]
    for a, b in zip(held[0][1:], held[1][1:], strict=True):
        assert np.allclose(a, b, rtol=1e-5, atol=1e-3)  # OpenCV rounds the same picture differently from call to call


def test_the_edges_of_the_masks_are_no_part_of_the_view():
    """They stay where they are when the camera moves, and would hold the match in its place."""
    stripes = [Zone(f"m{i}", ((i / 4, 0), (i / 4 + 0.06, 0), (i / 4 + 0.06, 1), (i / 4, 1))) for i in range(4)]
    w = Watch(hidden=stripes)
    w.look(shots(vs.look(world(1))), 600)
    w.look(shots(vs.look(world(1), 0.05)), 660)
    assert w.view.said[0] == "moved"


def test_the_text_that_a_camera_writes_into_its_picture_does_not_hold_it():
    import cv2

    def lettered(picture):
        return cv2.putText(picture.copy(), "2026-12-24 12:00 CAM 1", (10, 30), 0, 0.8, (255, 255, 255), 2)

    w = Watch().learned(lettered(vs.look(world(1))))
    w.look(shots(lettered(vs.look(world(1), 0.05))), 660)
    assert w.view.said[0] == "moved"


# -- the parts -------------------------------------------------------------------------------------------------------
def test_lasting():
    x = _Lasting(3, 2, 2)
    for t, so in enumerate([1, 1, 0, 1, 1]):
        x.step(bool(so), t)
    assert not x.so
    x.step(True, 5)
    assert x.so and x.since == 3
    x.step(False, 6)
    x.step(True, 7)
    x.step(False, 8)
    assert x.so
    x.step(False, 9)
    assert not x.so and x.ended == 8
    x.step(True, 10)
    assert not x.so and x.since == 10


def test_match_finds_a_shift_and_leaves_out_what_is_not_there():
    rng = np.random.default_rng(1)
    whole = rng.normal(size=(150, 240))
    a, there = whole[30:120, 40:200], np.ones((90, 160), bool)
    for dx, dy in ((0, 0), (5, 0), (-12, 7), (40, 22), (-40, -22)):
        b = whole[30 - dy:120 - dy, 40 - dx:200 - dx].copy()
        partly = there.copy()
        partly[20:60, 30:70] = False
        b[~partly] = 1e3
        found = match(a, there, b, partly)
        y, x = np.unravel_index(found.argmax(), found.shape)
        assert (x - FAR[0], y - FAR[1]) == (dx, dy) and found.max() == pytest.approx(1, abs=1e-6)
    assert match(a, there, a * 0, there).max() == -1 and match(a, there, a, ~there).max() == -1


# -- in a camera -----------------------------------------------------------------------------------------------------
class Cars:
    def __init__(self):
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        return []


class Clock:
    def __init__(self, monkeypatch):
        self.now = 5000.0
        monkeypatch.setattr(camera.time, "monotonic", lambda: self.now)


@pytest.fixture
def rig(monkeypatch):
    """A camera on a node whose frames and clock are given by hand. `minute(picture)` is one minute of it."""
    class Rig:
        def __init__(self, **config):
            self.clock, self.n = Clock(monkeypatch), 0
            self.cam = CameraAdapter("porch", "n1", {"source": "/dev/fake", "view_checks": list(BOTH), "zones": [
                {"name": "Drive", "polygon": ALL}], **config}, detector=Cars())
            monkeypatch.setattr(self.cam, "_advance", self._advance)
            self.fault, self.transport = None, MemoryTransport()
            self.node = EdgeNode("n1", [self.cam], PrivacyFilter(PrivacyPolicy(), "n1"), Spool(), self.transport)
            self.node.start()

        def _advance(self, now):
            if self.fault:
                raise self.fault

        def at(self):
            return T0 + self.n * M

        def minutes(self, picture, count):
            pictures = shots(picture, count=3)
            for _ in range(count):
                for i in range(60):
                    self.clock.now += 1
                    self.cam._process(pictures[i % 3], self.at())
                self.n += 1
                self.node.tick(self.at())
            return self.views()[-1:] and self.views()[-1][1]

        def sent(self, kind="sensor.view"):
            return [e for _, body in self.transport.log if (e := json.loads(body))["event_type"] == kind]

        def views(self):
            return [((camera.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")) - T0) // M,
                     *e["metadata"].values()) for e in self.sent()]
    return Rig


def test_the_reports_of_a_camera_that_is_moved_and_accepted(rig):
    r = rig()
    here, there = vs.look(world(1)), vs.look(world(1), 0.1)
    r.minutes(here, 80)
    assert r.views() == [(1, "learning", 59), (10, "ok", 0, "start"), (70, "ok", 3600)]
    r.minutes(there, 15)
    assert r.views()[3][:2] == (90, "moved") and r.views()[3][2] >= 540
    r.cam.apply_remote("zones", [{"name": "Drive", "polygon": ALL}])
    r.minutes(there, 25)
    assert [(v[1], *v[3:]) for v in r.views()[4:]] == [("learning",), ("ok", "person")]
    for e in r.sent():
        assert violation(e) is None and e["zone"] is None and e["privacy_class"] == "sensitive"
        assert set(e["metadata"]) <= set(EVENT_TYPES["sensor.view"]) and e["retention_category"] == "standard"


def test_from_the_picture_to_the_note_and_the_advisory(rig):
    r, core = rig(), CoreService(node_rate=0)
    r.minutes(vs.look(world(1)), 30)
    r.minutes(vs.covered(), 40)
    for _, body in r.transport.log:
        assert core.ingest(body, camera.datetime.fromisoformat(json.loads(body)["timestamp"].replace("Z", "+00:00"))
                           ) in ("accepted", "duplicate")
    Site(core).look(r.at())
    got = coverage(core, T0, r.at(), r.at(), Scope(("vision.",)))
    (note,) = got.notes
    assert (note.what, note.sensors) == ("blocked", (("n1", "porch"),)) and note.end == r.at()
    assert 28 * M <= note.start - T0 <= 32 * M
    assert [a["cause"] for a in advisories.views(core, set(), set(), r.at())] == ["view_blocked"]
    core.close()


def test_switching_off_and_on_learns_anew_and_the_zones_of_the_start_do_not(rig):
    r = rig()
    fresh = CameraAdapter("porch", "n1", r.cam.config, detector=Cars())
    fresh.apply_remote("zones", [{"name": "Drive", "polygon": ALL}])  # what the node does before it starts them
    fresh.start()
    assert fresh._view._accept is False and fresh._view._learned == "start"
    r.minutes(vs.look(world(1)), 12)
    r.cam.stop()
    assert r.cam._view.said is None and r.cam._view._reference is None and r.cam._view_told is None
    r.cam.start()
    r.minutes(vs.look(world(1)), 12)
    assert [v[1:] for v in r.views()] == [("learning", 59), ("ok", 0, "start"), ("learning", 59), ("ok", 0, "person")]


def test_a_view_that_flaps_is_told_at_most_every_ten_minutes(rig):
    r = rig()
    here = vs.look(world(1))
    r.minutes(here, 11)
    for _ in range(4):
        r.minutes(vs.covered(), 11)
        r.minutes(here, 4)
    said = r.views()
    times = [v[0] for v in said if v[1] == "ok" or v[2] >= 600]  # each cover is there, one stamped with its end
    assert all(b - a >= 0 for a, b in zip(times, times[1:], strict=False))
    assert [v[1] for v in said].count("blocked") == 4 and len(said) <= 10


def test_a_short_fault_between_two_reports_is_told_when_the_next_is_due(rig):
    r, core = rig(), CoreService(node_rate=0)
    here = vs.look(world(1))
    r.minutes(here, 61)
    r.minutes(vs.covered(), 9)
    assert r.views()[-1] == (70, "ok", 3600)
    r.minutes(vs.covered(), 8)
    r.minutes(here, 14)
    blocked, fine = r.views()[-2:]
    assert blocked[1] == "blocked" and fine[1] == "ok", r.views()
    for _, body in r.transport.log:
        core.ingest(body, camera.datetime.fromisoformat(json.loads(body)["timestamp"].replace("Z", "+00:00")))
    Site(core).look(r.at())
    (note,) = coverage(core, T0, r.at(), r.at(), Scope(("vision.",))).notes
    assert note.what == "blocked"
    assert abs(note.start - (T0 + 61 * M)) <= M and abs(note.end - (T0 + 78 * M)) <= M
    core.close()


def test_a_fault_that_was_over_before_the_next_report_is_stamped_with_its_end(rig):
    r = rig()
    here = vs.look(world(1))
    r.minutes(here, 70)
    r.cam._view_told = "ok", r.clock.now  # as if the hourly report had come a moment ago
    clock = r.clock.now
    r.cam._view.said = "blocked", clock - 540, None
    assert r.cam._view_report(r.at()) == []
    r.clock.now += 300
    r.cam._view_report(r.at())
    r.cam._view.said = "ok", clock + 200, None
    r.clock.now += 300
    a, b = r.cam._view_report(r.at())
    assert [(e.metadata["view"], e.metadata["for_s"]) for e in (a, b)] == [("blocked", 740), ("ok", 400)]
    assert camera.datetime.fromisoformat(b.timestamp.replace("Z", "+00:00")) - camera.datetime.fromisoformat(
        a.timestamp.replace("Z", "+00:00")) == timedelta(seconds=400)
    r.clock.now += 700
    assert r.cam._view_report(r.at()) == [], "once"


@pytest.mark.parametrize("rate", [8, 5, 1.5, 1])
def test_ten_minutes_are_ten_minutes_whatever_the_picture_rate(monkeypatch, rate):
    looks, clock = [], Clock(monkeypatch)
    c = CameraAdapter("cam", "n", {"source": "/dev/fake", "view_checks": ["frozen", "blocked"]}, detector=Cars())
    monkeypatch.setattr(c, "_look", lambda masked: looks.append(clock.now))
    rng = np.random.default_rng(3)
    picture, start = vs.scene(), clock.now
    for k in range(int(600 * rate)):
        clock.now = start + k / rate + rng.uniform(0, 0.03)
        c._process(picture, T0)
    assert 590 <= len(looks) <= 602
    clock.now += 3600
    before = len(looks)
    for _ in range(20):
        clock.now += 0.01
        c._process(picture, T0)
    assert len(looks) - before <= 2, "a pause is not caught up"


def test_a_report_is_no_sign_that_a_fault_is_over(rig):
    """The supervisor takes any event for one."""
    r = rig()
    here = vs.look(world(1))
    r.minutes(here, 11)
    r.fault = TimeoutError("camera stopped delivering frames")
    r.minutes(here, 62)
    told = len(r.sent())
    r.fault = None
    r.node.settle_s = 120
    r.minutes(here, 1)
    states = [e["metadata"]["state"] for e in r.sent("sensor.health")]
    assert len(r.sent()) == told and states[-1] == "failed"
    r.minutes(here, 4)
    assert len(r.sent()) == told + 1
    assert [e["metadata"]["state"] for e in r.sent("sensor.health")][-2:] == ["recovered", "ok"]


def test_a_check_that_raises_stops_no_counting_and_says_nothing_else(rig, monkeypatch, caplog):
    r = rig()
    here = vs.look(world(1))
    r.minutes(here, 11)
    calls = r.cam._detector.calls
    look = View._look
    monkeypatch.setattr(View, "_look", lambda self, picture, hidden, now: 1 // 0)
    r.minutes(here, 11)
    assert r.cam._detector.calls == calls + 660
    assert r.views()[-1][1] == "not_checked" and [e["metadata"]["state"] for e in r.sent("sensor.health")][-1] == "ok"
    said = [x.getMessage() for x in caplog.records if "check" in x.getMessage()]
    assert said == ["porch: the check for a camera that is blocked or was moved failed: ZeroDivisionError"]
    monkeypatch.setattr(View, "_look", look)
    r.minutes(here, 12)
    assert r.views()[-1][1:] == ("ok", 0, "error"), "not as after a start"


def test_one_error_does_not_make_a_moved_view_the_right_one(rig, monkeypatch):
    r = rig()
    there = vs.look(world(1), 0.1)
    r.minutes(vs.look(world(1)), 11)
    r.minutes(there, 15)
    assert r.views()[-1][1] == "moved"
    view_of, look = r.cam._view, View._look
    for errors in (1, camera.VIEW_ERRORS - 1):
        monkeypatch.setattr(View, "_look", lambda *a: 1 // 0)
        for _ in range(errors):
            r.clock.now += 1
            r.cam._process(there, r.at())
        monkeypatch.setattr(View, "_look", look)
        r.clock.now += 1
        r.cam._process(there, r.at())
    assert r.cam._view is view_of and view_of.said[0] == "moved"
    r.minutes(there, 62)
    assert {v[1] for v in r.views()[-1:]} == {"moved"}


def test_frozen_goes_on_when_the_other_check_breaks(monkeypatch):
    c = CameraAdapter("cam", "n", {"source": "/dev/fake", "view_checks": ["frozen", "blocked"]}, detector=Cars())
    monkeypatch.setattr(View, "sample", lambda *a: 1 // 0)
    monkeypatch.setattr(camera, "PERIOD_S", 0.0)
    for _ in range(61):
        c._process(vs.scene(), T0)
    assert c._frozen.stuck


def test_nothing_is_sent_without_the_checks_or_for_a_file(rig, monkeypatch):
    for config in ({"view_checks": []}, {"view_checks": ["frozen"]}, {"source": "street.mp4"}):
        r = rig(**config)
        assert r.cam._view is None
        r.minutes(vs.look(world(1)), 2)
        assert r.sent() == []


def test_a_masked_zone_is_left_out_like_a_mask(rig):
    r = rig(zones=[{"name": "Garden", "polygon": ALL}, {"name": "Drive", "polygon": ALL}])
    r.cam.protected_zones = frozenset({"Garden"})
    assert r.minutes(vs.look(world(1)), 2) == "not_checked"


def test_no_number_about_the_scene_leaves_the_camera(rig, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    r = rig(preview_path=str(tmp_path / "p.jpg"), preview_period_s=0)
    r.minutes(vs.look(world(1)), 11)
    r.minutes(vs.look(world(1), 0.1), 12)
    r.minutes(vs.covered(), 12)
    assert {v[1] for v in r.views()} == {"learning", "ok", "moved", "blocked"}
    for e in r.sent():
        assert set(e["metadata"]) <= {"view", "for_s", "learned"} and e["confidence"] == 1.0
    side = json.loads((tmp_path / "p.jpg.tracks.json").read_text())
    assert set(side) <= {"version", "boxes"} | set(r.cam._coverage.snapshot(T0))
    v = r.cam._view
    numbers = [f"{x:.3f}" for x in (v._reference.light, float(v._reference.edges.max()), v._light) if x]
    told = json.dumps([json.loads(b) for _, b in r.transport.log]) + json.dumps(vars(r.cam.health)) + caplog.text
    assert not any(n in told for n in numbers) and not re.search(r"shift|match|bright|outline", caplog.text)
    assert {p.name for p in tmp_path.iterdir()} == {"p.jpg", "p.jpg.tracks.json"}
    r.cam.stop()
    assert list(tmp_path.iterdir()) == [] and r.cam._view._reference is None


def test_a_report_never_says_more_than_a_day(rig):
    r = rig()
    r.minutes(vs.look(world(1)), 1)
    for ago, said in ((86399, 86399), (90000, 86400)):
        r.cam._view.said, r.cam._view_told = ("blocked", r.clock.now - ago, None), None
        (e,) = r.cam._view_report(T0)
        assert e.metadata["for_s"] == said


def test_what_is_held_is_an_outline_and_no_picture():
    """Numbers for 160 by 90 cells, averaged over a minute or more: never the brightness of a cell."""
    w = Watch().learned(vs.look(world(1)))
    w.look(shots(vs.look(world(1))), 30)
    arrays = {k: a for k, a in vars(w.view).items() if isinstance(a, np.ndarray)}
    assert set(arrays) == {"_sum", "_there", "_tiled", "_drawn"}  # the last three are made from the masks alone
    assert arrays["_drawn"].min() == 255 and arrays["_there"].dtype == bool
    assert w.view._reference.edges.shape == (90, 160) and w.view._minutes == []


def test_accept_and_the_end_of_a_minute_at_the_same_time(rig):
    """`told` may come between two looks: the next one does not say it again."""
    r = rig()
    r.minutes(vs.look(world(1)), 10)
    r.node.tick(r.at() + timedelta(seconds=1))
    r.node.tick(r.at() + timedelta(seconds=2))
    assert [v[1] for v in r.views()] == ["learning", "ok"]
