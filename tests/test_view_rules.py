"""The rules of the view check (ADR-0035) at their exact limits, with numbers instead of pictures. What they make of a
made-up scene is in test_view_checks.py."""
import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

from signalweave_adapter_vision import view
from signalweave_adapter_vision.view import FAR, GRID, View, _Fit, _Seen, match
from signalweave_adapter_vision.zones import Zone

BOTH = ("blocked", "moved")
SAME, NOWHERE = _Fit(0.9, 0.9, (0, 0)), _Fit(0.1, 0.3, (30, 0))


def at(x, y=0):
    return _Fit(0.1, 0.8, (x, y))


def tiles(*strong, weak=0.0):
    """Edges: the first tiles have the strengths `strong`, all others `weak`."""
    each = np.full(144, weak, np.float32)
    each[:len(strong)] = strong
    return np.kron(each.reshape(9, 16), np.ones((10, 10), np.float32))


def checking(*checks, reference=None, light=100.0):
    v = View(checks or BOTH)
    v._draw((360, 640), [])
    if reference is not None:
        v._reference = _Seen(reference, light)
    return v


def judged(v, *fits, light=100.0, edges=None, now=0.0):
    for k, fit in enumerate(fits):
        v._fit = lambda *_, fit=fit: fit
        v._judge(_Seen(tiles(weak=1.0) if edges is None else edges, light), now + 60 * k)
    return v


def test_the_limits_are_those_of_the_decision():
    assert (view.MIN_VISIBLE, view.BLACK, view.TILES, view.TILE_DETAIL, view.MIN_TILES) == (0.35, 12, (16, 9), 5, 10)
    assert (view.LOST, view.BLOCKED, view.CLEAR, view.LOOKS_ON, view.LOOKS_OFF) == (0.25, 0.6, 0.4, 600, 120)
    assert (view.MINUTE, view.LEARN, view.FAR, view.SHIFTED) == (60, 10, (40, 22), 3)
    assert (view.ALIKE, view.SURE, view.WORSE, view.MOVED_ON, view.BACK_ON) == (0.4, 0.45, 0.2, 10, 3)
    assert (view.UNLIKE, view.UNLIKE_ANY_LIGHT, view.SAME_LIGHT, view.MIX_EVERY, view.MIX) == (60, 1440, 1.5, 60, 0.1)


# -- how two outlines fit -----------------------------------------------------------------------------------------
def test_when_a_fit_is_elsewhere_and_when_it_is_the_same(monkeypatch):
    for name, value in (("SURE", 0.5), ("WORSE", 0.25), ("ALIKE", 0.5)):  # numbers that a float holds exactly
        monkeypatch.setattr(view, name, value)
    assert _Fit(0.25, 0.5, (3, 0)).elsewhere and _Fit(0.25, 0.5, (0, -3)).elsewhere
    assert not _Fit(0.25, 0.5, (2, 2)).elsewhere and not _Fit(0.3, 0.5, (3, 0)).elsewhere
    assert not _Fit(0.2, 0.49, (3, 0)).elsewhere
    assert _Fit(0.5, 0.5, (0, 0)).same and not _Fit(0.49, 0.49, (0, 0)).same and not _Fit(0.5, 0.75, (3, 0)).same


def test_a_fit_within_one_cell_is_in_place(monkeypatch):
    v = checking()
    for dy in range(-2, 3):
        for dx in range(-2, 3):
            found = np.zeros((2 * FAR[1] + 1, 2 * FAR[0] + 1))
            found[FAR[1] + dy, FAR[0] + dx] = 0.9
            monkeypatch.setattr(view, "match", lambda *_, found=found: found)
            near = max(abs(dx), abs(dy)) <= 1
            assert v._fit(_Seen(tiles(), 1.0), _Seen(tiles(), 1.0)) == (0.9 if near else 0.0, 0.9, (dx, dy))


def test_two_outlines_are_compared_only_where_enough_is_visible_in_both():
    a, there = np.random.default_rng(2).normal(size=(90, 160)), np.ones((90, 160), bool)
    for share, found in ((0.25, False), (0.35, True)):
        partly = there.copy()
        partly[:, round(160 * share):] = False
        out = match(a, there, a, partly)
        assert out.shape == (45, 81) and (out[22, 40] == pytest.approx(1)) == found


def test_the_outline_is_the_strength_relative_to_that_around():
    v = checking()
    assert v._outline(_Seen(tiles(weak=10.0), 1.0)) == pytest.approx(np.full((90, 160), 1 / 1.3), abs=1e-4)
    assert (v._outline(_Seen(tiles(), 1.0)) == 0).all()
    spike = np.zeros((90, 160), np.float32)
    spike[45, 80] = 9.0
    assert v._outline(_Seen(spike, 1.0))[45, 80] == pytest.approx(1 / (1 / 225 + 0.3 / 14400), rel=1e-3)
    v._draw((360, 640), [Zone("m", ((0.3, 0.3), (0.6, 0.3), (0.6, 0.6), (0.3, 0.6)))])
    out = v._outline(_Seen(tiles(weak=10.0) * v._there, 1.0))
    assert out[v._there] == pytest.approx(1 / 1.3, abs=1e-4), "also beside what is hidden"


# -- each minute ---------------------------------------------------------------------------------------------------
def test_a_shift_must_stay_for_ten_minutes_in_a_row():
    ref = tiles(weak=1.0)
    assert not judged(checking(reference=ref), *[at(10)] * 9)._moved.so
    assert judged(checking(reference=ref), *[at(10)] * 10)._moved.so
    assert judged(checking(reference=ref), *[at(10), at(11), at(9, 1)] * 4)._moved.so, "it may shake by a cell"
    for other in (at(12), at(10, 2), NOWHERE, SAME):
        v = judged(checking(reference=ref), *[at(10)] * 9, other)
        assert not v._moved.so
        assert not judged(v, *[at(10)] * 9)._moved.so and judged(v, at(10))._moved.so, other


def test_a_moved_view_stays_so_until_it_matches_for_three_minutes():
    v = judged(checking(reference=tiles(weak=1.0)), *[at(10)] * 10)
    assert judged(v, *[NOWHERE] * 5, *[at(25)] * 5, SAME, SAME, at(10), SAME, SAME)._moved.so
    assert not judged(v, SAME)._moved.so


def test_a_view_that_matches_nowhere_counts_in_the_light_of_the_reference():
    for light, so in ((150.0, True), (151.0, False), (100 / 1.51, False), (80.0, True)):
        assert judged(checking(reference=tiles(weak=1.0)), *[NOWHERE] * 60, light=light)._other.so is so
    assert not judged(checking(reference=tiles(weak=1.0)), *[NOWHERE] * 59)._other.so


@pytest.mark.parametrize("checks", [BOTH, ("blocked",)])
def test_each_hour_a_tenth_of_the_minute_is_mixed_in(checks):
    v = checking(*checks, reference=tiles(weak=10.0))
    told = {"light": 200.0, "edges": tiles(weak=20.0)}
    judged(v, *[SAME] * 59, **told)
    assert v._reference.light == 100
    for light, strength in ((110, 11), (119, 11.9)):
        judged(v, SAME, **told)
        assert v._reference.light == pytest.approx(light)
        assert v._reference.edges == pytest.approx(tiles(weak=strength), rel=1e-5)
        judged(v, *[SAME] * 59, **told)
        assert v._reference.light == pytest.approx(light)


def test_what_matches_a_cell_beside_is_not_mixed_in():
    v = judged(checking(reference=tiles(weak=10.0)), *[_Fit(0.9, 0.9, (1, 0))] * 70, light=200.0)
    assert v._reference.light == 100 and judged(v, SAME, light=200.0)._reference.light == pytest.approx(110)


# -- each look -----------------------------------------------------------------------------------------------------
def test_the_tiles_that_may_be_used_have_half_of_their_cells():
    v = checking()
    assert v._detail(tiles(3.0, 9.0, 5.0))[:4].tolist() == [9, 5, 3, 0] and len(v._detail(tiles())) == 144
    v._tiled = v._tiled.copy()
    v._tiled[0, 0], v._tiled[0, 1] = 50, 49
    assert len(v._detail(tiles())) == 143


def test_which_part_of_the_tiles_lost_its_detail():
    v = checking(reference=tiles(*[20.0] * 9, 5.0, weak=4.9))
    assert v._lost(tiles(*[5.0] * 9, 1.25), 100.0) == 0, "a quarter is left"
    assert v._lost(tiles(*[5.0] * 4, *[4.9] * 6), 100.0) == pytest.approx(0.5)
    assert v._lost(tiles(*[6.0] * 10), 200.0) == 0, "more light asks for no more"
    assert v._lost(tiles(*[2.5] * 10), 50.0) == 0 and v._lost(tiles(*[2.4] * 9, 1.0), 50.0) == pytest.approx(0.9)
    assert checking(reference=tiles())._lost(tiles(), 100.0) == 0


def test_blocked_begins_at_six_tenths_and_ends_under_four():
    v = checking(reference=tiles(*[20.0] * 10))

    def lost(count, looks):
        for _ in range(looks):
            v._compare(tiles(*[20.0] * (10 - count)), 100.0, 0.0)
        return v._blocked.so
    assert not lost(5, 700) and v._looks == 700 % 60, "what is not blocked is compared"
    assert not lost(6, 599) and v._looks == 700 % 60, "and what is blocked is not"
    assert lost(6, 1)
    assert lost(4, 500) and lost(3, 119) and not lost(3, 1)


def test_without_the_check_nothing_is_blocked_but_it_is_not_compared_either():
    v = checking("moved", reference=tiles(*[20.0] * 10))
    for _ in range(700):
        v._compare(tiles(), 100.0, 0.0)
    assert not v._blocked.so and v._looks == 0


def test_a_scene_needs_ten_tiles_with_detail_to_be_learned():
    v = checking()

    def view_of(edges, looks):
        v._see = lambda *_: _Seen(edges, 100.0)
        return [v._look(np.zeros((360, 640, 3)), [], 0.0) for _ in range(looks)][-1]
    assert view_of(tiles(*[5.0] * 9), 59) == "learning" and view_of(tiles(*[5.0] * 9), 1) == "not_checked"
    assert view_of(tiles(*[5.0] * 10), 1) == "learning" and v._looks == 1


def test_a_minute_is_the_mean_of_its_looks():
    v, minutes = checking(reference=tiles(weak=10.0)), []
    v._judge = lambda seen, now: minutes.append((round(seen.light, 3), round(float(seen.edges.mean()), 3)))
    for minute in range(3):
        for k in range(60):
            v._compare(tiles(weak=10.0 + minute + k % 2), 100.0 + minute + k % 2, 0.0)
    assert minutes == [(100.5, 10.5), (101.5, 11.5), (102.5, 12.5)]


def test_the_exact_limits_of_the_light_and_of_the_masks(monkeypatch):
    v = checking()
    for light, dark in ((12.0, 0), (11.9, 1)):
        v._see = lambda *_, light=light: _Seen(tiles(weak=9.0), light)
        looks = v._looks
        v._look(np.zeros((360, 640, 3)), [], 0.0)
        assert (v._dark._yes, v._looks) == (dark, looks + 1 - dark)
    monkeypatch.setattr(view, "MIN_VISIBLE", 0.25)
    v._draw = lambda *_: None
    for cells, told in ((40, "learning"), (39, "not_checked")):
        v._there = np.zeros((90, 160), bool)
        v._there[:, :cells] = True
        assert v._look(np.zeros((360, 640, 3)), [], 0.0) == told


def test_a_look_that_differs_takes_back_four():
    v = checking()
    for x in (v._dark, v._blocked):
        for so in [True] * 10 + [False]:
            x.step(so, 0.0)
        assert x._yes == 6


def test_what_had_begun_begins_again_when_it_gets_dark_or_blocked_and_what_is_so_stays():
    def begun(*checks):
        v = checking(*checks, reference=tiles(*[20.0] * 10))
        for x in (v._moved, v._other, v._blocked, v._blind):
            x.step(True, 0.0)
        v._sum, v._light, v._looks = v._sum + 1.0, 50.0, 7
        return v
    fine, night, cover = _Seen(tiles(*[20.0] * 10), 100.0), _Seen(tiles(), 3.0), _Seen(tiles(), 100.0)

    def look(v, seen, count):
        v._see = lambda *_: seen
        return [v._look(np.zeros((360, 640, 3)), [], 1.0) for _ in range(count)][-1]
    v = begun()
    assert look(v, night, 599) != "dark" and (v._moved._yes, v._blocked._yes, v._looks) == (1, 1, 7)
    assert look(v, night, 1) == "dark"
    assert [x._yes for x in (v._moved, v._other, v._blocked, v._blind)] == [0] * 4
    assert (v._light, v._looks, float(np.sum(v._sum))) == (0.0, 0, 0.0)
    v._blocked.so, v._blocked._yes = True, 600
    look(v, night, 5)
    assert v._blocked._yes == 600
    for check, other in (("blocked", "_blind"), ("moved", "_blocked")):
        v = begun(check)
        assert look(v, cover, 598) == "ok" and v._moved._yes == 1
        assert look(v, cover, 1) == {"blocked": "blocked", "moved": "not_checked"}[check]
        assert (v._moved._yes, v._other._yes, v._looks, getattr(v, other)._yes) == (0, 0, 0, 1)
        v._moved.so = True
        assert look(v, fine, 119) == {"blocked": "blocked", "moved": "moved"}[check]
        v._moved.so = False
        assert look(v, fine, 1) == "ok"


def test_that_a_view_was_learned_is_said_only_while_it_is_news():
    scene, night = _Seen(tiles(weak=20.0), 100.0), _Seen(tiles(), 3.0)

    def told(*looks):
        v, now, out = checking(), 0.0, []
        v._fit = lambda *_: SAME
        for seen, count in looks:
            v._see = lambda *_, seen=seen: seen
            for _ in range(count):
                v.sample(np.zeros((360, 640, 3)), [], now)
                now += 1
            out.append((v.said[0], v.said[2]))
        return out
    assert told((scene, 600), (night, 600), (scene, 120)) == [("ok", "start"), ("dark", None), ("ok", None)]
    assert told((night, 600), (scene, 600)) == [("dark", None), ("ok", "start")]


# -- a picture -----------------------------------------------------------------------------------------------------
def test_the_edges_of_a_step():
    p = np.full((90, 160, 3), 50, np.uint8)
    p[:, 80:] = 150
    seen = checking()._see(p, [])
    assert seen.light == pytest.approx(100) and seen.edges[45, 77:83].tolist() == [0, 100, 300, 300, 100, 0]
    p = np.full((90, 160, 3), 50, np.uint8)
    p[45:] = 150
    assert checking()._see(p, []).edges[42:48, 80].tolist() == [0, 100, 300, 300, 100, 0]


def test_two_cells_beside_a_hidden_place_are_left_out():
    v = checking()
    v._draw((GRID[1] * 4, GRID[0] * 4), [Zone("m", ((0.25, 0.2), (0.5, 0.2), (0.5, 0.6), (0.25, 0.6)))])
    rows, columns = np.nonzero(~v._there)
    first, last = (rows.min(), columns.min()), (rows.max(), columns.max())
    assert (first, last) == ((16, 38), (55, 82)), "the zone touches the rows 18 to 53 and the columns 40 to 80"
    assert (~v._there).sum() == (last[0] - first[0] + 1) * (last[1] - first[1] + 1)
