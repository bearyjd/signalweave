"""Live overlay and suggested zones (camera-setup-5, -3; EXPERIMENTAL, W10). Simulated camera tracks only."""
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_adapter_vision import coverage
from signalweave_adapter_vision.camera import SIDECAR, CameraAdapter
from signalweave_adapter_vision.coverage import COLS, ROWS, Coverage, box_masked, cell_of
from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.zones import parse_zones
from signalweave_api.app import PREVIEW_MAX_AGE_S, create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService, suggest
from signalweave_core.suggest import NOTE, valid_grid
from signalweave_core.suggest import suggest as suggest_zones
from signalweave_events import make_event

T0 = datetime(2026, 3, 1, 8, tzinfo=timezone.utc)
PW = "correct horse battery"
H = {"x-signalweave": "1"}
MASK = {"name": "neighbor", "polygon": [[0, 0], [0.3, 0], [0.3, 1], [0, 1]]}
FRAME = np.full((120, 160, 3), 90, np.uint8)


def at(s):
    return T0 + timedelta(seconds=s)


def person(x, y, w=0.12, h=0.25):
    return Detection("person", (x - w / 2, y - h, x + w / 2, y), 0.9)


class Script:
    """A detector that returns what the test says for the next frame."""

    def __init__(self):
        self.next = []

    def detect(self, frame):
        return self.next


def camera(tmp_path, **cfg):
    spy = Script()
    cam = CameraAdapter("cam", "n", {"source": "x.avi", "min_hits": 2, "max_age_s": 3, "zones": [
        {"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}], **cfg}, detector=spy)
    cam.protected_zones = frozenset()  # as the node sets it: none masked
    return cam, spy


def visit(cam, spy, t, start, stop, stay_s=8):
    """One simulated visitor: walks from `start` to `stop` in 24 frames, stands there `stay_s` seconds, leaves.
    Returns the clock after the track has expired."""
    for i in range(25):
        f = i / 24
        spy.next = [person(start[0] + (stop[0] - start[0]) * f, start[1] + (stop[1] - start[1]) * f)]
        cam._process(FRAME, at(t)); t += 1
    for _ in range(stay_s):
        spy.next = [person(*stop)]
        cam._process(FRAME, at(t)); t += 1
    spy.next = []
    for _ in range(5):  # unseen long enough (max_age_s) for the track to end
        cam._process(FRAME, at(t)); t += 1
    return t


GATE, DOOR = (0.15, 0.85), (0.8, 0.35)  # planted: visitors arrive at the gate, and stand at the door


def planted(tmp_path, visits=12, **cfg):
    cam, spy = camera(tmp_path, preview_path=str(tmp_path / "p.jpg"), preview_period_s=0, **cfg)
    t = 0
    for _ in range(visits):
        t = visit(cam, spy, t, GATE, DOOR)
    return cam


# -- the grid -------------------------------------------------------------------------------------------------
def test_grid_counts_where_tracks_start_stop_and_stand_still(tmp_path):
    cam = planted(tmp_path)
    g = cam._coverage.snapshot(at(1000))
    assert g["cols"] == COLS and g["rows"] == ROWS and valid_grid(g)
    assert g["starts"][cell_of(*GATE)] == 12 and sum(g["starts"]) == 12
    assert g["stops"][cell_of(*DOOR)] == 12 and sum(g["stops"]) == 12
    assert g["dwell"][cell_of(*DOOR)] > 12 * 6 and sum(g["dwell"]) < g["dwell"][cell_of(*DOOR)] * 1.2


def test_one_frame_false_positives_and_motion_boxes_count_nothing(tmp_path):
    cam, spy = camera(tmp_path)
    spy.next = [person(0.5, 0.5)]
    cam._process(FRAME, at(0))
    spy.next = [Detection("motion", (0.1, 0.1, 0.4, 0.4), 0.5)] * 5
    for i in range(1, 12):
        cam._process(FRAME, at(i))
    assert sum(sum(cam._coverage.snapshot(at(12))[k]) for k in ("starts", "stops", "dwell")) == 0


def test_a_masked_area_adds_no_count_and_no_box(tmp_path):
    cam, spy = camera(tmp_path, masks=[MASK], preview_path=str(tmp_path / "p.jpg"), preview_period_s=0)
    t = visit(cam, spy, 0, (0.1, 0.8), (0.15, 0.4))  # inside the mask
    g = cam._coverage.snapshot(at(t))
    assert sum(g["starts"]) + sum(g["stops"]) + sum(g["dwell"]) == 0
    spy.next = [person(0.15, 0.4), person(0.7, 0.5)]
    cam._process(FRAME, at(t))
    side = json.loads(open(f"{tmp_path / 'p.jpg'}{SIDECAR}").read())
    assert [b["box"][0] > 0.3 for b in side["boxes"]] == [True]


def test_box_masked_catches_a_mask_crossing_the_box_without_a_corner_in_it():
    thin = parse_zones([{"name": "m", "polygon": [[0.45, 0.0], [0.5, 0.0], [0.5, 1.0], [0.45, 1.0]]}])
    assert box_masked(thin, (0.3, 0.3, 0.7, 0.6))  # no corner of either inside the other
    assert not box_masked(thin, (0.6, 0.3, 0.9, 0.6))


def test_the_window_is_bounded_and_every_age_comes_from_the_clock_passed_in():
    c = Coverage()

    class T:  # a confirmed track
        kind, confirmed, origin, foot, last_seen = "person", True, (0.5, 0.5), (0.5, 0.5), None

    def new():
        t = T(); return t

    for h in range(100):  # 100 hours of one start an hour
        c.observe([], [], at(h * 3600), [new()])
    g = c.snapshot(at(99 * 3600))
    assert sum(g["starts"]) == coverage.WINDOW_H + 1  # 73 hourly buckets at most (the newest is part of the window)
    # a long downtime (5 days of nothing, then a snapshot) empties it; no frame was needed to expire it
    assert sum(c.snapshot(at(99 * 3600 + 5 * 86400))["starts"]) == 0
    # a clock step back (-2 h) starts a new bucket and neither drops nor doubles what is there
    d = Coverage()
    d.observe([], [], at(10 * 3600), [new()])
    d.observe([], [], at(8 * 3600), [new()])
    assert sum(d.snapshot(at(8 * 3600))["starts"]) == 2 and len(d._buckets) == 2
    # a step forward by hours (DST-like) is one bucket per jump, never a run of empty ones
    e = Coverage()
    e.observe([], [], at(0), [new()])
    e.observe([], [], at(7200), [new()])
    assert len(e._buckets) == 2


# -- the sidecar ------------------------------------------------------------------------------------------------
def test_sidecar_holds_numbers_and_closed_class_names_only_and_goes_when_the_camera_stops(tmp_path):
    cam = planted(tmp_path, visits=2)
    spy = cam._detector
    spy.next = [person(0.6, 0.6), Detection("vehicle", (0.1, 0.1, 0.4, 0.3), 0.8, "car", "red")]
    cam._process(FRAME, at(500))
    side = json.loads(open(f"{tmp_path / 'p.jpg'}{SIDECAR}").read())
    assert set(side) == {"version", "boxes", "cols", "rows", "hours", "starts", "stops", "dwell"}
    assert [b["kind"] for b in side["boxes"]] == ["person", "vehicle"]
    assert all(set(b) == {"kind", "box"} and all(isinstance(v, float) for v in b["box"]) for b in side["boxes"])
    assert "red" not in json.dumps(side) and "car" not in json.dumps(side)  # no category, colour or id
    assert oct(os.stat(f"{tmp_path / 'p.jpg'}{SIDECAR}").st_mode & 0o777) == "0o640"
    cam.stop()
    assert list(tmp_path.iterdir()) == []
    assert cam._coverage.snapshot(at(600))["starts"] == [0.0] * (COLS * ROWS)


def test_no_sidecar_without_a_preview(tmp_path):
    cam, spy = camera(tmp_path)
    visit(cam, spy, 0, GATE, DOOR)
    assert list(tmp_path.iterdir()) == []


NEIGHBOUR = {"name": "neighbour", "polygon": [[0, 0.5], [0.3, 0.5], [0.3, 1], [0, 1]]}
ROAD = {"name": "road", "polygon": [[0.5, 0], [1, 0], [1, 1], [0.5, 1]]}


def stands(cam, spy, t, x, y, seconds=300):
    spy.next = [person(x, y)]
    for _ in range(seconds):
        cam._process(FRAME, at(t)); t += 1
    spy.next = []
    for _ in range(5):
        cam._process(FRAME, at(t)); t += 1
    return t


def total(cam, t):
    g = cam._coverage.snapshot(at(t))
    return sum(sum(g[k]) for k in ("starts", "stops", "dwell"))


def test_a_masked_zone_adds_no_count_no_box_and_no_suggestion(tmp_path):
    cam, spy = camera(tmp_path, zones=[NEIGHBOUR, ROAD], preview_path=str(tmp_path / "p.jpg"), preview_period_s=0)
    cam.protected_zones = frozenset({"neighbour"})  # as the node sets it
    t = stands(cam, spy, 0, 0.15, 0.8)
    assert total(cam, t) == 0
    assert suggest_zones(cam._coverage.snapshot(at(t)), [ROAD["polygon"]]) == []
    spy.next = [person(0.15, 0.8), person(0.7, 0.5)]
    cam._process(FRAME, at(t))
    side = json.loads(open(f"{tmp_path / 'p.jpg'}{SIDECAR}").read())
    assert [b["box"][0] > 0.3 for b in side["boxes"]] == [True]
    t = stands(cam, spy, t + 1, 0.7, 0.5, 20)
    assert total(cam, t) > 0  # elsewhere it still counts


def test_counts_are_dropped_when_their_place_becomes_a_masked_zone(tmp_path):
    cam, spy = camera(tmp_path, zones=[ROAD])
    cam.protected_zones = frozenset({"neighbour"})
    t = stands(cam, spy, 0, 0.15, 0.8, 20)
    t = stands(cam, spy, t, 0.7, 0.3, 20)
    before = total(cam, t)
    cam.apply_remote("zones", [NEIGHBOUR, ROAD])  # refused: the name is protected, so it is not added
    assert total(cam, t) == before
    cam.tracker.zones = parse_zones([NEIGHBOUR, ROAD])
    cam.protected_zones = frozenset({"neighbour"})
    cam._process(FRAME, at(t))
    g = cam._coverage.snapshot(at(t))
    assert all(g[k][cell_of(0.15, 0.8)] == 0 for k in ("starts", "stops", "dwell"))
    assert g["starts"][cell_of(0.7, 0.3)] == 1 and 0 < total(cam, t) < before


def test_a_camera_not_told_which_zones_are_masked_counts_and_boxes_nothing(tmp_path):
    cam, spy = camera(tmp_path, preview_path=str(tmp_path / "p.jpg"), preview_period_s=0)
    del cam.protected_zones  # as for an isolated one
    t = stands(cam, spy, 0, 0.5, 0.5, 20)
    spy.next = [person(0.5, 0.5)]
    cam._process(FRAME, at(t))
    assert total(cam, t) == 0
    assert json.loads(open(f"{tmp_path / 'p.jpg'}{SIDECAR}").read())["boxes"] == []


# -- the heuristic ----------------------------------------------------------------------------------------------
def contains(rect, pt):
    (x0, y0), _, (x1, y1), _ = rect
    return x0 <= pt[0] <= x1 and y0 <= pt[1] <= y1


def test_suggestions_find_the_planted_spots_and_say_they_are_experimental(tmp_path):
    cam = planted(tmp_path)
    out = suggest_zones(cam._coverage.snapshot(at(1000)))
    assert len(out) == 2
    assert {tuple(contains(s["polygon"], p) for p in (GATE, DOOR)) for s in out} == {(True, False), (False, True)}
    door = next(s for s in out if contains(s["polygon"], DOOR))
    assert door["reason"] == "Tracks often start, end or pause here." and 0 < door["share"] <= 1
    assert all(len(s["polygon"]) == 4 and all(0 <= v <= 1 for p in s["polygon"] for v in p) for s in out)
    assert "Experimental" in NOTE and "check it" in NOTE


def test_too_little_activity_or_a_zone_already_there_suggests_nothing(tmp_path):
    cam = planted(tmp_path, visits=1)
    assert suggest_zones(cam._coverage.snapshot(at(1000))) == []  # one visit: below MIN_TOTAL
    g = planted(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path)._coverage.snapshot(at(1000))
    around_door = [[0.6, 0.1], [1.0, 0.1], [1.0, 0.6], [0.6, 0.6]]
    out = suggest_zones(g, [around_door])
    assert len(out) == 1 and contains(out[0]["polygon"], GATE)
    assert suggest_zones({**g, "starts": g["starts"][:-1]}) == []  # a grid of the wrong shape is not believed


def reference(grid, existing):
    """A slower, independent version of `suggest`: union-find over hot cells, written from the docstring."""
    from signalweave_core import suggest as m

    n = m.COLS * m.ROWS
    score = [grid["starts"][i] + grid["stops"][i] + grid["dwell"][i] / 10 for i in range(n)]
    total = sum(score)
    if total < 20:
        return []
    hot = [i for i in range(n) if score[i] >= max(2, 0.25 * max(score))]
    parent = {i: i for i in hot}

    def find(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for i in hot:
        for j in hot:
            if i < j and abs(i % m.COLS - j % m.COLS) <= 1 and abs(i // m.COLS - j // m.COLS) <= 1:
                parent[find(i)] = find(j)
    groups = {}
    for i in hot:
        groups.setdefault(find(i), []).append(i)
    out = []
    for cells in groups.values():
        if sum(score[i] for i in cells) < 0.1 * total:
            continue
        xs, ys = [i % m.COLS for i in cells], [i // m.COLS for i in cells]
        rect = (min(xs) / m.COLS, min(ys) / m.ROWS, (max(xs) + 1) / m.COLS, (max(ys) + 1) / m.ROWS)
        if (rect[2] - rect[0]) * (rect[3] - rect[1]) > 0.5:
            continue
        cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
        if any(inside(p, cx, cy) or (rect[0] <= sum(q[0] for q in p) / len(p) <= rect[2]
                                     and rect[1] <= sum(q[1] for q in p) / len(p) <= rect[3]) for p in existing):
            continue
        out.append((round(sum(score[i] for i in cells) / total, 2), [round(v, 4) for v in rect]))
    return sorted(out, key=lambda o: (-o[0], [[o[1][0], o[1][1]]]))[:3]


def inside(poly, x, y):
    c = False
    for k in range(len(poly)):
        (x1, y1), (x2, y2) = poly[k], poly[(k + 1) % len(poly)]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            c = not c
    return c


def test_the_heuristic_agrees_with_a_slower_reference_on_random_grids():
    rnd, checked = random.Random(7), 0
    for _ in range(300):
        n = COLS * ROWS
        grid = {"cols": COLS, "rows": ROWS, "hours": 72, "starts": [0.0] * n, "stops": [0.0] * n, "dwell": [0.0] * n}
        for _ in range(rnd.randint(1, 5)):  # a few blobs plus noise
            cx, cy = rnd.randrange(COLS), rnd.randrange(ROWS)
            for dx in range(-rnd.randint(0, 2), rnd.randint(0, 2) + 1):
                for dy in range(-rnd.randint(0, 2), rnd.randint(0, 2) + 1):
                    if 0 <= cx + dx < COLS and 0 <= cy + dy < ROWS:
                        grid[rnd.choice(("starts", "stops", "dwell"))][(cy + dy) * COLS + cx + dx] += rnd.randint(1, 40)
        for _ in range(rnd.randint(0, 20)):
            grid["starts"][rnd.randrange(n)] += 1
        existing = [[[0.0, 0.0], [0.3, 0.0], [0.3, 0.3], [0.0, 0.3]]] * rnd.randint(0, 1)
        got = [(s["share"], [v for p in (s["polygon"][0], s["polygon"][2]) for v in p])
               for s in suggest_zones(grid, existing)]
        assert got == reference(grid, existing)
        checked += bool(got)
    assert checked > 100  # the comparison saw suggestions, not only empty answers


def grid_with(**layers):
    return {"cols": 16, "rows": 12, **{k: [0] * 192 for k in ("starts", "stops", "dwell")}, **layers}


def test_a_patch_over_half_the_frame_is_not_suggested():
    g = grid_with(starts=[0] * 192)
    for y in range(10):
        for x in range(12):  # 12 x 10 of 16 x 12 cells: 62 % of the frame, all busy
            g["starts"][y * COLS + x] = 5
    assert suggest_zones(g) == []
    g = grid_with(starts=[0] * 192)
    for y in range(6):
        for x in range(8):  # a quarter of the frame is fine
            g["starts"][y * COLS + x] = 5
    assert len(suggest_zones(g)) == 1


def test_constants_agree_between_the_adapter_and_the_core():
    assert (suggest.COLS, suggest.ROWS, suggest.HOURS) == (COLS, ROWS, coverage.WINDOW_H)


@pytest.mark.parametrize("bad", [None, [], {"cols": 16}, grid_with(starts=[]), grid_with(starts=[float("nan")] * 192),
                                 grid_with(starts=[-1] * 192), grid_with(starts=["9"] * 192),
                                 grid_with(starts=[True] * 192), grid_with(starts=[float("inf")] * 192)])
def test_a_malformed_grid_is_never_used(bad):
    assert not valid_grid(bad) and suggest_zones(bad) == []


# -- the API ----------------------------------------------------------------------------------------------------
@pytest.fixture
def stack(tmp_path):
    db, auth, preview = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), tmp_path / "p.jpg"
    core = CoreService(db, profile="production")
    e = make_event(sensor_id="edge-a-cam", node_id="edge-a", event_type="sensor.zones", when=datetime.now(timezone.utc),
                   adapter="synthetic", synthetic=True, event_id="wt-00000001", zone="Door",
                   metadata={"polygon": [0.6, 0.1, 1.0, 0.1, 1.0, 0.6, 0.6, 0.6]})
    assert core.ingest(json.dumps(e.to_dict()), datetime.now(timezone.utc)) == "accepted"
    core.close()
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, PW, role)
    return db, auth, preview


def client(stack, role=None):
    db, auth, preview = stack
    c = TestClient(create_app(db, auth, secure_cookie=False, preview_path=str(preview)), base_url="http://localhost")
    if role:
        assert c.post("/api/login", json={"username": role, "password": PW}, headers=H).status_code == 200
    return c


def write(stack, side=None, jpg=True, age=0):
    _, _, preview = stack
    if jpg:
        preview.write_bytes(b"\xff\xd8 not really a picture")
    if side is not None:
        p = f"{preview}{SIDECAR}"
        open(p, "w").write(side if isinstance(side, str) else json.dumps(side))
    for p in (preview, f"{preview}{SIDECAR}"):
        if os.path.exists(p) and age:
            os.utime(p, (time.time() - age, time.time() - age))


def good_side(tmp_path):
    return json.loads(open(f"{tmp_path / 'p.jpg'}{SIDECAR}").read())


def test_routes_need_an_operator_and_a_fresh_frame(stack):
    for path in ("/api/preview/detections", "/api/zones/suggestions"):
        assert client(stack).get(path).status_code == 401
        assert client(stack, "viewer").get(path).status_code == 403
        assert client(stack, "operator").get(path).status_code == 404  # nothing written yet
    write(stack, {"boxes": []})
    o = client(stack, "operator")
    assert o.get("/api/preview/detections").json()["boxes"] == []
    write(stack, {"boxes": []}, age=PREVIEW_MAX_AGE_S + 5)  # both too old
    assert o.get("/api/preview/detections").status_code == 404
    write(stack, {"boxes": []}, age=0)
    os.utime(stack[2], (time.time() - PREVIEW_MAX_AGE_S - 5,) * 2)  # frame gone stale, sidecar fresh: still no boxes
    assert o.get("/api/preview/detections").status_code == 404
    assert o.get("/api/zones/suggestions").status_code == 404


def test_overlay_returns_only_clean_boxes_with_closed_class_names(stack):
    junk = [{"kind": "person", "box": [0.1, 0.1, 0.3, 0.5]},
            {"kind": "person", "box": [0.1, 0.1, 0.3, 0.5], "track_id": "t1234abcd", "name": "Alice"},  # extras dropped
            {"kind": "face", "box": [0.1, 0.1, 0.3, 0.5]}, {"kind": "Person", "box": [0.1, 0.1, 0.3, 0.5]},
            {"kind": "vehicle", "box": [0.1, 0.1, 1.5, 0.5]}, {"kind": "vehicle", "box": [0.5, 0.5, 0.2, 0.9]},
            {"kind": "vehicle", "box": [0.1, 0.1, 0.3]}, {"kind": "vehicle", "box": ["0", 0, 1, 1]},
            {"kind": "animal", "box": [0.1, 0.1, 0.2, float("nan")]}, {"kind": "package", "box": [True, 0, 1, 1]},
            "person", None, {"kind": "motion", "box": [0.0, 0.0, 1.0, 1.0]}]
    write(stack, json.dumps({"boxes": junk}).replace("NaN", "NaN"))
    out = client(stack, "operator").get("/api/preview/detections").json()
    assert [b["kind"] for b in out["boxes"]] == ["person", "person", "motion"]
    assert all(set(b) == {"kind", "box"} for b in out["boxes"])  # nothing the file added came through
    assert "Experimental" in out["note"] and "Alice" not in json.dumps(out) and "t1234abcd" not in json.dumps(out)
    write(stack, {"boxes": [{"kind": "person", "box": [0.1, 0.1, 0.2, 0.2]}] * 80})
    assert len(client(stack, "operator").get("/api/preview/detections").json()["boxes"]) == 50
    for bad in ("not json", "[]", '{"boxes": 5}', "", "{" * 10):
        write(stack, bad)
        r = client(stack, "operator").get("/api/preview/detections")
        assert r.status_code in (200, 404) and (r.status_code == 404 or r.json()["boxes"] == []), bad
    write(stack, "x" * 70_000)
    assert client(stack, "operator").get("/api/preview/detections").status_code == 404  # larger than any real sidecar


def test_suggestions_route_from_the_adapters_counts_leaves_out_existing_zones_and_stores_nothing(stack, tmp_path):
    cam = planted(tmp_path)
    side = good_side(tmp_path)
    write(stack, side)
    o = client(stack, "operator")
    out = o.get("/api/zones/suggestions").json()
    assert out["note"] == NOTE and out["window_hours"] == 72
    # the camera reports a zone "Door" around the door: only the gate is suggested
    assert len(out["suggestions"]) == 1 and contains(out["suggestions"][0]["polygon"], GATE)
    assert set(out["suggestions"][0]) == {"polygon", "reason", "share"}
    write(stack, {**side, "starts": [-1] * 192})  # not believed
    assert o.get("/api/zones/suggestions").status_code == 404
    write(stack, {"boxes": []})  # a sidecar without counts
    assert o.get("/api/zones/suggestions").status_code == 404
    cam.stop()
    # nothing was stored for the answers: the database still holds only the one zone report
    core = CoreService(stack[0], profile="production")
    assert [e["event_type"] for e in core.events()] == ["sensor.zones"]
    core.close()
    assert {p.name for p in stack[2].parent.iterdir()} <= {"core.db", "core.db-shm", "core.db-wal", "auth.db"}
