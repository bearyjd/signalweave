"""Tests that kill the mutants of suggest.py that the first tests let live (scripts/mutants_new_modules.py).
Hand-made grids of counts; no camera, no track."""
import math

from signalweave_core import suggest as sg
from signalweave_core.suggest import COLS, ROWS, _inside, suggest, valid_grid

N = COLS * ROWS


def grid(starts=None, stops=None, dwell=None):
    """Each argument: {(x, y): value}."""
    out = {"cols": COLS, "rows": ROWS}
    for name, cells in (("starts", starts), ("stops", stops), ("dwell", dwell)):
        v = [0.0] * N
        for (x, y), n in (cells or {}).items():
            v[y * COLS + x] = n
        out[name] = v
    return out


def box(x0, y0, x1, y1):
    """The rectangle `suggest` reports for cells x0..x1, y0..y1 (inclusive)."""
    return [[round(x0 / COLS, 4), round(y0 / ROWS, 4)], [round((x1 + 1) / COLS, 4), round(y0 / ROWS, 4)],
            [round((x1 + 1) / COLS, 4), round((y1 + 1) / ROWS, 4)], [round(x0 / COLS, 4), round((y1 + 1) / ROWS, 4)]]


def test_the_limits_are_the_documented_ones():
    assert (sg.MIN_TOTAL, sg.HOT_FRACTION, sg.MIN_CELL, sg.MIN_PATCH_SHARE, sg.MAX_AREA, sg.MAX_SUGGESTIONS) == (
        20.0, 0.25, 2.0, 0.10, 0.5, 3)
    assert sg.DWELL_PER_VISIT == 10.0 and (COLS, ROWS) == (16, 12)


def test_a_grid_is_believed_only_in_exactly_the_expected_shape():
    ok = grid({(1, 1): 5})
    assert valid_grid(ok) is True
    assert valid_grid("grid") is False and valid_grid(None) is False and valid_grid([]) is False
    assert valid_grid({**ok, "cols": 15}) is False and valid_grid({**ok, "rows": 13}) is False
    assert valid_grid({k: v for k, v in ok.items() if k != "stops"}) is False
    for layer in ("starts", "stops", "dwell"):
        assert valid_grid({**ok, layer: tuple(ok[layer])}) is False
        assert valid_grid({**ok, layer: ok[layer][:-1]}) is False
        assert valid_grid({**ok, layer: ok[layer] + [0]}) is False
        for bad in (math.nan, math.inf, -1, -0.001, True, "1", None, 1.5e9, 1e9 + 1):
            assert valid_grid({**ok, layer: [bad] + ok[layer][1:]}) is False, (layer, bad)
        for fine in (0, 0.0, 1e9, 3, 2.5):
            assert valid_grid({**ok, layer: [fine] + ok[layer][1:]}) is True, (layer, fine)


def test_the_point_in_polygon_test_is_half_open_and_handles_a_concave_shape():
    sq = [[0.2, 0.2], [0.4, 0.2], [0.4, 0.4], [0.2, 0.4]]
    assert _inside(sq, 0.3, 0.3) is True
    for x, y in [(0.1, 0.3), (0.5, 0.3), (0.3, 0.1), (0.3, 0.5), (0.1, 0.2), (0.5, 0.2), (0.1, 0.4), (0.5, 0.4)]:
        assert _inside(sq, x, y) is False, (x, y)
    assert _inside(sq, 0.3, 0.2) is True and _inside(sq, 0.3, 0.4) is False  # the lower edge is in, the upper is out
    tri = [[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]]
    assert _inside(tri, 0.2, 0.2) is True and _inside(tri, 0.8, 0.8) is False and _inside(tri, 0.4, 0.55) is True
    assert _inside(tri, 0.6, 0.45) is False and _inside(tri, 0.5, 0.49) is True
    assert _inside(sq, 0.2, 0.3) is True and _inside(sq, 0.4, 0.3) is False  # the left edge is in, the right is out
    shifted = [[0.1, 0.1], [0.9, 0.1], [0.1, 0.9]]  # a triangle whose slanted edge starts above y=0
    assert [_inside(shifted, x, y) for x, y in [(0.4, 0.4), (0.6, 0.6), (0.45, 0.5), (0.55, 0.5), (0.8, 0.15)]] == [
        True, False, True, False, True]
    ell = [[0, 0], [1, 0], [1, 0.5], [0.5, 0.5], [0.5, 1], [0, 1]]  # an L: the top right is missing
    assert _inside(ell, 0.25, 0.75) is True and _inside(ell, 0.75, 0.25) is True
    assert _inside(ell, 0.75, 0.75) is False and _inside(ell, 1.5, 0.25) is False
    assert _inside([[0, 0], [1, 1], [0, 1]], 0.7, 0.4) is False  # a slanted edge left of the point
    assert _inside([[0, 0], [1, 1], [0, 1]], 0.4, 0.7) is True


def test_activity_of_twenty_is_enough_and_less_is_not():
    assert suggest(grid({(3, 3): 20})) == [{"polygon": box(3, 3, 3, 3), "reason": sg.REASONS["edge"], "share": 1.0}]
    assert suggest(grid({(3, 3): 19.99})) == []
    assert len(suggest(grid({(3, 3): 5}, {(3, 3): 5}, {(3, 3): 100}))) == 1  # 5 + 5 + 100 / 10
    assert suggest(grid({(3, 3): 5}, {(3, 3): 5}, {(3, 3): 99})) == []


def test_a_cell_is_hot_from_a_quarter_of_the_busiest_and_at_least_two():
    out = suggest(grid({(2, 2): 100, (8, 8): 25}))
    assert [s["polygon"] for s in out] == [box(2, 2, 2, 2), box(8, 8, 8, 8)] and out[1]["share"] == 0.2
    assert [s["polygon"] for s in suggest(grid({(2, 2): 100, (8, 8): 24.9}))] == [box(2, 2, 2, 2)]
    # the floor of two: ten cells of two each are hot (the quarter of the busiest would be 0.5); 1.9 is not
    row = {(x, 6): 2 for x in range(3, 13)}
    assert [s["polygon"] for s in suggest(grid(row, None, {(2, 6): 19, (13, 6): 19}))] == [box(3, 6, 12, 6)]
    row = {(x, 6): 2 for x in range(3, 13)}
    assert [s["polygon"] for s in suggest(grid({**row, (2, 6): 1.99}))] == [box(3, 6, 12, 6)]
    assert [s["polygon"] for s in suggest(grid({**row, (2, 6): 2}))] == [box(2, 6, 12, 6)]


def test_a_patch_needs_a_tenth_of_all_the_activity():
    cold = {(x, 0): 24 for x in range(5)} | {(5, 0): 5}  # below a quarter of 100: not hot, but counted: 125
    out = suggest(grid({(2, 6): 100, (8, 8): 25, **cold}))  # 250 in all: 25 is exactly a tenth
    assert [s["share"] for s in out] == [0.4, 0.1]
    out = suggest(grid({(2, 6): 100, (8, 8): 25, **cold, (6, 0): 0.5}))  # 250.5: 25 is under a tenth
    assert [s["share"] for s in out] == [0.4]


def test_a_rectangle_of_exactly_half_the_frame_is_suggested_and_more_is_not():
    half = {(x, y): 2 for x in range(8) for y in range(12)}
    out = suggest(grid(half))
    assert [s["polygon"] for s in out] == [box(0, 0, 7, 11)] and out[0]["share"] == 1.0
    more = {(x, y): 2 for x in range(9) for y in range(12)}
    assert suggest(grid(more)) == []


def test_neighbours_join_across_diagonals_but_not_around_the_edge_of_the_frame():
    out = suggest(grid({(3, 3): 20, (4, 4): 20}))
    assert [s["polygon"] for s in out] == [box(3, 3, 4, 4)]
    out = suggest(grid({(3, 3): 20, (5, 5): 20}))
    assert len(out) == 2
    # the right edge of one row is not next to the left edge of the next
    out = suggest(grid({(15, 3): 20, (0, 4): 20}))
    assert sorted(s["polygon"] for s in out) == sorted([box(15, 3, 15, 3), box(0, 4, 0, 4)])
    out = suggest(grid({(0, 3): 20, (15, 2): 20}))
    assert len(out) == 2
    out = suggest(grid({(0, 0): 20, (15, 11): 20}))
    assert len(out) == 2
    assert [s["polygon"] for s in suggest(grid({(0, 0): 20, (1, 0): 20, (0, 1): 20}))] == [box(0, 0, 1, 1)]


def test_the_three_best_are_kept_best_first_and_the_numbers_are_rounded():
    cells = {(1, 1): 50, (4, 4): 40, (7, 7): 30, (10, 10): 20, (13, 2): 10}
    out = suggest(grid(cells))
    assert [s["share"] for s in out] == [0.33, 0.27, 0.2]  # 50, 40 and 30 of 150
    assert out[0]["polygon"] == [[0.0625, 0.0833], [0.125, 0.0833], [0.125, 0.1667], [0.0625, 0.1667]]
    assert len(out) == 3 == sg.MAX_SUGGESTIONS


def test_the_reason_says_edge_stay_or_both():
    assert suggest(grid({(3, 3): 30}))[0]["reason"] == sg.REASONS["edge"]
    assert suggest(grid(None, {(3, 3): 30}))[0]["reason"] == sg.REASONS["edge"]
    assert suggest(grid(None, None, {(3, 3): 300}))[0]["reason"] == sg.REASONS["stay"]
    both = suggest(grid({(3, 3): 8}, None, {(3, 3): 200}))  # edge 8, stay 20
    assert both[0]["reason"] == sg.REASONS["both"]
    assert suggest(grid({(3, 3): 20}, None, {(3, 3): 50}))[0]["reason"] == sg.REASONS["both"]  # 20 and 5: a quarter
    assert suggest(grid({(3, 3): 24}, None, {(3, 3): 50}))[0]["reason"] == sg.REASONS["edge"]  # 24 and 5: less
    assert suggest(grid({(3, 3): 5}, None, {(3, 3): 240}))[0]["reason"] == sg.REASONS["stay"]  # 5 and 24
    assert suggest(grid({(3, 3): 10}, None, {(3, 3): 130}))[0]["reason"] == sg.REASONS["both"]  # 10 and 13


def test_a_zone_that_is_already_there_hides_the_rectangle_it_covers():
    g = grid({(8, 6): 40})  # the rectangle is x 0.5..0.5625, y 0.5..0.5833
    r = box(8, 6, 8, 6)
    assert suggest(g, []) == suggest(g, None) == suggest(g)
    assert len(suggest(g)) == 1
    around = [[0.4, 0.4], [0.7, 0.4], [0.7, 0.7], [0.4, 0.7]]  # holds the centre
    assert suggest(g, [around]) == []
    corner = [[0.45, 0.45], [0.53, 0.45], [0.53, 0.53], [0.45, 0.53]]  # holds no centre but its middle is...
    assert len(suggest(g, [corner])) == 1  # ...at (0.49, 0.49): outside the rectangle's x, so it stays
    inside = [[0.51, 0.51], [0.53, 0.51], [0.53, 0.53], [0.51, 0.53]]  # small, wholly inside, not around the centre
    assert suggest(g, [inside]) == []
    right_y_wrong_x = [[0.1, 0.5], [0.2, 0.5], [0.2, 0.58], [0.1, 0.58]]
    assert len(suggest(g, [right_y_wrong_x])) == 1
    right_x_wrong_y = [[0.5, 0.1], [0.55, 0.1], [0.55, 0.2], [0.5, 0.2]]
    assert len(suggest(g, [right_x_wrong_y])) == 1
    # the middle of the zone exactly on the rectangle's edge counts as inside it (left, right, top, bottom)
    for cx, cy in [(0.5, 0.55), (0.5625, 0.55), (0.53, 0.5), (0.53, 7 / 12)]:
        z = [[cx - 0.01, cy - 0.01], [cx + 0.01, cy - 0.01], [cx + 0.01, cy + 0.01], [cx - 0.01, cy + 0.01]]
        assert suggest(g, [z]) == [], (cx, cy)
    for cx, cy in [(0.4999, 0.55), (0.5626, 0.55), (0.53, 0.4999), (0.53, 7 / 12 + 0.0001)]:
        z = [[cx - 0.01, cy - 0.01], [cx + 0.01, cy - 0.01], [cx + 0.01, cy + 0.01], [cx - 0.01, cy + 0.01]]
        assert len(suggest(g, [z])) == 1, (cx, cy)
    assert r  # (the rectangle the cases above are drawn around)
