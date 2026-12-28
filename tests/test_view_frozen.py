"""A camera that keeps sending the same picture (ADR-0032). Made-up pictures only: no camera was asked."""
import json
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("cv2")

from coverage_site import T0, M, Site, at
from signalweave_adapter_vision import camera, view
from signalweave_adapter_vision.camera import CameraAdapter, PictureFrozen
from signalweave_adapter_vision.detector import Detection
from signalweave_adapter_vision.view import Frozen
from signalweave_adapter_vision.zones import Zone
from signalweave_core.attention import TEXT, Attention
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_edge.node import EdgeNode
from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
from signalweave_edge.spool import Spool
from signalweave_edge.transport import MemoryTransport
from signalweave_events.privacy import EVENT_TYPES, violation
from view_scenes import Show, noisy, scene

ALL = ((0, 0), (1, 0), (1, 1), (0, 1))
LEFT = Zone("left", ((0, 0), (0.4, 0), (0.4, 1), (0, 1)))


def feed(frozen, pictures, hidden=()):
    """What the check says after each picture."""
    out = []
    for p in pictures:
        frozen.sample(p, list(hidden))
        out.append(frozen.stuck)
    return out


def live(count, seed=3, picture=None):
    rng = np.random.default_rng(seed)
    return [noisy(scene() if picture is None else picture, rng) for _ in range(count)]


# -- the check alone ------------------------------------------------------------------------------------------------
def test_a_still_scene_with_the_noise_of_a_sensor_is_not_frozen():
    assert not any(feed(Frozen(), live(200)))


def test_sixty_repeats_are_a_frozen_picture_and_five_new_ones_end_it():
    f, one = Frozen(), scene()
    assert feed(f, [one] * 61) == [False] * 60 + [True]  # the first is not a repeat
    assert feed(f, live(4) + [one]) == [True] * 5
    assert feed(f, live(5, seed=4)) == [True] * 4 + [False]
    assert feed(f, [one] * 60) == [False] * 59 + [True], "a picture that was held before is no news"


def test_one_new_picture_starts_the_count_again():
    f, one = Frozen(), scene()
    assert not any(feed(f, [one] * 60 + live(1) + [one] * 59))
    assert feed(f, [one]) == [True]


@pytest.mark.parametrize("length,found", [(2, True), (4, True), (64, True), (65, False)])
def test_a_loop_of_up_to_64_pictures_is_found(length, found):
    assert any(feed(Frozen(), live(length) * (1 + 200 // length))) is found


def test_a_stream_needs_more_repeats():
    assert feed(Frozen(view.REPEATS_STREAM), [scene()] * 301) == [False] * 300 + [True]


@pytest.mark.parametrize("picture", [
    np.zeros((180, 320, 3), np.uint8), scene() // 12, np.full((180, 320, 3), 255, np.uint8),
    np.full((180, 320, 3), 120, np.uint8)], ids=["black", "very dark", "overexposed", "flat"])
def test_a_picture_that_shows_nothing_is_never_judged(picture):
    """With masks too: their edges are no detail, and no light."""
    stripes = [Zone(f"m{i}", ((i / 20, 0), (i / 20 + 0.01, 0), (i / 20 + 0.01, 1), (i / 20, 1))) for i in range(1, 20)]
    for masks in ([], [LEFT], stripes):
        shown = camera.Blackout()(picture, masks)
        assert not any(feed(Frozen(), [shown] * 200, masks))


def test_repeats_in_the_dark_count_for_nothing_and_new_pictures_there_do():
    f, one, black, rng = Frozen(), scene(), np.zeros((180, 320, 3), np.uint8), np.random.default_rng(1)
    assert not any(feed(f, [one] * 60 + [black] * 200))
    feed(f, [one] * 61)
    assert f.stuck and all(feed(f, [black] * 200)), "a black picture does not end it"
    assert not feed(f, [noisy(black, rng) for _ in range(5)])[-1]


def cells(value, share):
    """A picture of one pixel for each cell, black but for a chequered part of the given share."""
    picture = np.zeros((90, 160, 3), np.uint8)
    flat = picture.reshape(-1, 3)
    flat[:round(share * len(flat))] = value
    return picture


@pytest.mark.parametrize("picture,judged", [
    (cells(24, 0.6), True), (cells(23, 0.6), False), (cells(245, 0.6), True), (cells(246, 0.6), False),
    (cells(120, 0.05), True), (cells(120, 0.049), False)])
def test_where_dark_and_overexposed_begin(monkeypatch, picture, judged):
    monkeypatch.setattr(view, "MIN_DETAIL", 0.0)
    assert Frozen()._shows_something(picture, []) is judged


@pytest.mark.parametrize("across", [True, False])
@pytest.mark.parametrize("step,judged", [(1, True), (0, False)])
def test_a_slope_is_detail(step, judged, across):
    """One step of brightness from cell to cell is 8 in the measure, and none is 0."""
    slope = 60 + step * np.arange(90)
    grey = np.tile(slope[:, None], (1, 160)) if not across else np.tile(60 + step * np.arange(160), (90, 1))
    assert Frozen()._shows_something(np.dstack([grey] * 3).astype(np.uint8), []) is judged


def test_detail_is_measured_away_from_the_edges_of_a_mask(monkeypatch):
    """The slope is 8 everywhere but at the sides, which are hidden: exactly the limit is enough."""
    slope = np.dstack([np.tile(60 + np.arange(160), (90, 1))] * 3).astype(np.uint8)
    sides = [Zone("a", ((0, 0), (0.1, 0), (0.1, 1), (0, 1))), Zone("b", ((0.9, 0), (1, 0), (1, 1), (0.9, 1)))]
    monkeypatch.setattr(view, "MIN_DETAIL", 8.0)
    assert Frozen()._shows_something(slope, sides) and not Frozen()._shows_something(slope, [])


@pytest.mark.parametrize("away,seen", [(1, False), (2, True), (3, True)])
@pytest.mark.parametrize("side", ["left", "right", "above", "below"])
def test_one_cell_beside_a_mask_is_left_out(monkeypatch, side, away, seen):
    monkeypatch.setattr(view, "MIN_DETAIL", 0.0)
    monkeypatch.setattr(view, "MIN_LIT", 0.001)
    picture, box = np.zeros((90, 160, 3), np.uint8), ((60, 30), (100, 30), (100, 60), (60, 60))  # corners masked too
    where = {"left": np.s_[:, 60 - away], "right": np.s_[:, 100 + away],
             "above": np.s_[30 - away, :], "below": np.s_[60 + away, :]}[side]
    picture[where] = 120
    if side in ("left", "right"):
        picture[:33], picture[58:] = 0, 0
    else:
        picture[:, :63], picture[:, 98:] = 0, 0
    mask = Zone("m", tuple((x / 159, y / 89) for x, y in box))
    assert Frozen()._shows_something(picture, [mask]) is seen


@pytest.mark.parametrize("rows,judged", [(44, True), (12, False)])
def test_a_narrow_strip_between_two_masks_is_judged(rows, judged):
    """Of a picture 720 high: 44 rows are five cells and a half, 12 are not enough for one away from both masks."""
    top, end = 340 / 720, (340 + rows) / 720
    masks = [Zone("a", ((0, 0), (1, 0), (1, top), (0, top))), Zone("b", ((0, end), (1, end), (1, 1), (0, 1)))]
    assert feed(Frozen(), [scene(width=1280, height=720)] * 62, masks)[-1] is judged


@pytest.mark.filterwarnings("error")  # numpy warns at the mean of nothing
def test_a_picture_that_is_all_hidden_shows_nothing():
    assert Frozen()._shows_something(scene(), [Zone("all", ALL)]) is False


def test_what_happens_in_a_masked_or_protected_place_changes_no_answer():
    f, one, rng = Frozen(), scene(), np.random.default_rng(5)

    def moving():
        p = one.copy()
        p[:, :120] = rng.integers(0, 255, (180, 120, 3))
        return p

    assert feed(f, [moving() for _ in range(61)], [LEFT])[-1]
    assert all(feed(f, [moving() for _ in range(30)], [LEFT])), "and it ends no fault, which would tell of it"
    assert not any(feed(Frozen(), [one] * 100, [Zone("all", ALL)]))


# -- the settings ---------------------------------------------------------------------------------------------------
def made(source="/dev/fake", **config):
    return CameraAdapter("cam", "n", {"source": source, "detector": "motion", **config})


def test_the_check_is_off_unless_it_is_named():
    assert made()._frozen is None and made(view_checks=[])._frozen is None
    assert made(0)._frozen is None and made("rtsp://camera/1")._frozen is None
    on = {"view_checks": ["frozen"]}
    assert [made(s, **on)._frozen._needed for s in ("/dev/fake", 0, "rtsp://camera/1", "rtsps://camera/1")] == [
        60, 60, 300, 300]
    assert made("street.mp4", **on)._frozen is None


@pytest.mark.parametrize("checks", [["covered"], ["frozen", "dark"], "frozen", [["frozen"]], None, True])
def test_another_word_is_refused_at_the_start_and_the_other_sensors_go_on(caplog, checks):
    cfg = EdgeConfig(node_id="n", adapters=[
        {"type": "camera", "id": "cam", "source": "rtsp://user:secret@camera/1", "view_checks": checks},
        {"type": "sim-weather", "id": "wx"}])
    with pytest.raises(ValueError, match=re.escape('view_checks must be a list of "frozen", "blocked" and "moved"')):
        build_adapters(cfg)
    caplog.clear()
    cam, weather = build_adapters(cfg, strict=False)
    assert "n-cam: view_checks must be" in caplog.text and "secret" not in caplog.text
    with pytest.raises(ValueError):
        cam.poll(at(0))
    assert weather.poll(at(0)) is not None


# -- in a running camera --------------------------------------------------------------------------------------------
class Cars:
    """A detector that sees a car while `here` is set."""

    def __init__(self):
        self.here, self.calls = False, 0

    def detect(self, frame):
        self.calls += 1
        return [Detection("vehicle", (0.2, 0.2, 0.6, 0.8), 0.9)] if self.here else []


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.002)


@pytest.fixture
def show(monkeypatch):
    shown = Show()
    monkeypatch.setattr(camera, "_capture", shown)
    monkeypatch.setattr(camera, "PERIOD_S", 0.0)  # look at every picture, so that a minute passes quickly
    return shown


@pytest.fixture
def cam(show):
    c = CameraAdapter("porch", "n1", {"source": "/dev/fake", "view_checks": ["frozen"], "max_fps": 1000, "min_hits": 1,
                                      "hit_period_s": 0, "max_age_s": 0.01}, detector=Cars())
    yield c
    c.stop()


def utcnow():
    return datetime.now(timezone.utc)


def frozen(cam, show, *pictures):
    show.stick(*pictures)
    wait_for(lambda: cam._frozen.stuck)


def test_the_poll_reports_it_and_detection_goes_on(cam, show):
    cam.poll(utcnow())
    frozen(cam, show)
    with pytest.raises(PictureFrozen):
        cam.poll(utcnow())
    calls = cam._detector.calls
    wait_for(lambda: cam._detector.calls > calls + 5)
    assert cam._reader and cam._worker and len(show.captures) == 1, "the camera is not closed"
    show.live()
    wait_for(lambda: not cam._frozen.stuck)
    assert cam.poll(utcnow()) == []


def test_a_preview_that_cannot_be_written_does_not_hide_it(cam, show, tmp_path):
    cam.config |= {"preview_path": str(tmp_path / "no" / "p.jpg"), "preview_period_s": 0}
    cam.poll(utcnow())
    wait_for(lambda: cam._preview_error)
    frozen(cam, show)
    with pytest.raises(PictureFrozen):
        cam.poll(utcnow())


def test_a_camera_that_is_opened_again_is_still_frozen_until_new_pictures_come(cam, show):
    t = utcnow()
    cam.poll(t)
    frozen(cam, show)
    show.captures[0].unplugged = True
    wait_for(lambda: cam._worker.error)
    with pytest.raises(ConnectionError):
        cam.poll(t)
    with pytest.raises(PictureFrozen):  # at the very poll that opens it again
        cam.poll(t + timedelta(seconds=6))
    wait_for(lambda: cam._worker.processed > 10)
    assert len(show.captures) == 2 and cam._frozen.stuck
    show.live()
    wait_for(lambda: not cam._frozen.stuck)


def test_switching_it_off_forgets_everything(cam, show):
    cam.poll(utcnow())
    frozen(cam, show)
    cam.stop()
    assert not cam._frozen.stuck and not cam._frozen._held and cam._frozen._repeats == 0
    cam.start()
    assert cam.poll(utcnow()) == []


def test_one_picture_a_second_is_looked_at_by_a_clock_that_is_never_set(monkeypatch):
    seen, clock = [], [100.0]
    monkeypatch.setattr(Frozen, "sample", lambda self, picture, hidden: seen.append(clock[0]))
    monkeypatch.setattr(camera.time, "monotonic", lambda: clock[0])
    c = CameraAdapter("cam", "n", {"source": "/dev/fake", "view_checks": ["frozen"]}, detector=Cars())
    for i in range(41):  # ten seconds at four pictures a second, while the wall clock is all over the place
        clock[0] = 100 + i / 4
        c._process(scene(), T0 + timedelta(hours=random.Random(i).randint(-9, 9)))
    assert seen == [100.0 + i for i in range(11)]


def test_only_the_masked_picture_is_looked_at_and_protected_zones_are_named(monkeypatch):
    seen = []
    monkeypatch.setattr(Frozen, "sample", lambda self, picture, hidden: seen.append((picture, hidden)))
    c = CameraAdapter("cam", "n", {"source": "/dev/fake", "view_checks": ["frozen"], "masks": [
        {"name": "neighbour", "polygon": LEFT.polygon}], "zones": [
        {"name": "garden", "polygon": ALL}, {"name": "drive", "polygon": ALL}]}, detector=Cars())
    c.protected_zones = frozenset({"garden"})
    c._process(scene(), T0)
    (picture, hidden), = seen
    assert picture[:, :120].max() == 0 and picture.max() > 0
    assert [z.name for z in hidden] == ["neighbour", "garden"]


def test_a_file_is_never_judged(monkeypatch):
    class File:
        def isOpened(self):  # noqa: N802
            return True

        def read(self):
            return True, scene()

        def release(self):
            pass

    monkeypatch.setattr(camera, "_capture", lambda source: File())
    monkeypatch.setattr(camera, "PERIOD_S", 0.0)
    c = CameraAdapter("cam", "n", {"source": "street.mp4", "view_checks": ["frozen"]}, detector=Cars())
    for i in range(100):
        c.poll(T0 + timedelta(seconds=i))
    assert c._detector.calls == 100


def test_a_check_that_raises_stops_neither_the_camera_nor_the_counting(cam, show, monkeypatch, caplog):
    cam.poll(utcnow())
    frozen(cam, show)

    def broken(self, picture, hidden):
        raise MemoryError(f"picture {picture[0, 0]}")

    monkeypatch.setattr(Frozen, "sample", broken)
    calls = cam._detector.calls
    wait_for(lambda: cam._detector.calls > calls + 10)
    cam._detector.here = True
    events = []
    wait_for(lambda: events.extend(cam.poll(utcnow())) or events)  # no poll raises: what is not checked is no fault
    assert [e.event_type for e in events] == ["vision.vehicle.entered"] and cam._worker.error is None
    told = [r.getMessage() for r in caplog.records if "frozen" in r.getMessage()]
    assert told == ["porch: the check for a frozen picture failed: MemoryError"]


# -- the whole way, from the camera to what the figures say ---------------------------------------------------------
class Run:
    """A node with the made-up camera, ticked once a minute by the site's clock. `sent`: its events, in order."""

    def __init__(self, cam):
        self.cam, self.transport = cam, MemoryTransport()
        self.node = EdgeNode("n1", [cam], PrivacyFilter(PrivacyPolicy(), "n1"), Spool(), self.transport)
        self.node.start()

    def minutes(self, first, last):
        for m in range(first, last):
            if self.cam._worker:  # at least one new picture between two ticks, or the camera is silent
                done = self.cam._worker.processed
                wait_for(lambda done=done: self.cam._worker.processed > done
                         and self.cam._reader.received > self.cam._frames_seen)
            self.node.tick(T0 + m * M)

    @property
    def sent(self):
        return [json.loads(body) for _, body in self.transport.log]

    def health(self):
        return [(e["metadata"]["state"], e["metadata"]["error"]) for e in self.sent
                if e["event_type"] == "sensor.health" and e["metadata"]["state"] != "ok"]


@pytest.fixture
def site():
    s = Site()
    yield s
    s.core.close()


def reports(run):
    return [e for e in run.sent if e["event_type"].startswith("sensor.")]


def made_at(event):
    return datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))


def deliver(site, events, came=None):
    for e in events:
        assert site.core.ingest(json.dumps(e), came or made_at(e) + timedelta(seconds=2)) == "accepted"


def frozen_hour(cam, show):
    """Fine, then frozen from minute 60, then fine again from minute 120."""
    run = Run(cam)
    run.minutes(0, 60)
    frozen(cam, show)
    run.minutes(60, 120)
    show.live()
    wait_for(lambda: not cam._frozen.stuck)
    run.minutes(120, 180)
    return run


def told(site, *a):
    return [(round(x * 60), round(y * 60), what) for x, y, what in site.told(*a)]


# "recovered" comes two minutes after the last poll that failed (node.py, `settle_s`)
HOUR_LOST = [(0, 60, "watched"), (60, 121, "failed"), (121, 179, "watched")]


@pytest.mark.parametrize("order", ["live", "late", "shuffled", "fault last", "end first"])
def test_the_time_of_the_fault_is_not_watched_whatever_the_order_of_the_reports(cam, show, site, order):
    run = frozen_hour(cam, show)
    assert run.health() == [("degraded", "PictureFrozen"), ("failed", "PictureFrozen"), ("recovered", "PictureFrozen")]
    events, end = reports(run), at(3)
    if order == "live":
        deliver(site, events)
    else:  # the node was cut off for minutes 30 to 170
        cut = [e for e in events if at(0.5) <= made_at(e) < end - 10 * M]
        rest = [e for e in events if e not in cut]
        if order == "shuffled":
            random.Random(4).shuffle(cut)
        elif order != "late":
            of = {"fault last": ("degraded", "failed"), "end first": ("ok", "degraded", "failed")}[order]
            cut.sort(key=lambda e: e["metadata"].get("state") in of)
        deliver(site, rest)
        deliver(site, cut, end - M)
    site.look(3)
    assert told(site, 0, at(0) + 179 * M, 3) == HOUR_LOST
    got = site.ask(0, 3).as_json()
    assert got["not_watched_s"] == 61 * 60 and got["now"] == "watched"


def test_a_fault_that_stands_is_not_watched_up_to_now(cam, show, site):
    run = Run(cam)
    run.minutes(0, 60)
    frozen(cam, show)
    run.minutes(60, 180)
    deliver(site, reports(run))
    site.look(3)
    assert told(site, 0, 3) == [(0, 60, "watched"), (60, 180, "failed")]


def test_a_restart_does_not_hide_a_picture_that_stays_frozen(cam, show, site):
    run = Run(cam)
    run.minutes(0, 60)
    frozen(cam, show)
    run.minutes(60, 90)
    run.node.stop(T0 + 90 * M)
    again = Run(cam)
    again.minutes(90, 92)  # nothing is known in the first minute, so the node says "ok"
    frozen(cam, show)
    again.minutes(92, 120)
    show.live()
    wait_for(lambda: not cam._frozen.stuck)
    again.minutes(120, 180)
    deliver(site, reports(run) + reports(again))
    site.look(3)
    # no report ended the first fault, so the node may have been down since its last "ok" (`_begun_by_fault`)
    assert told(site, 0, at(0) + 179 * M, 3) == [
        (0, 55, "watched"), (55, 60, "restarted"), (60, 121, "failed"), (121, 179, "watched")]


def test_events_go_on_while_the_fault_stands_and_are_no_recovery(cam, show):
    run = Run(cam)
    run.minutes(0, 3)
    frozen(cam, show)
    run.minutes(3, 10)
    for m in range(10, 40, 3):  # a car comes and goes, seen by a detector that does not mind
        cam._detector.here = not cam._detector.here
        wait_for(lambda: cam._events or cam.fault_pending)
        run.minutes(m, m + 3)
    seen = [e["event_type"] for e in run.sent if e["event_type"].startswith("vision.")]
    assert seen == ["vision.vehicle.entered", "vision.vehicle.exited"] * 5
    assert run.health() == [("degraded", "PictureFrozen"), ("failed", "PictureFrozen")]
    assert "ok" not in [e["metadata"].get("state") for e in run.sent if e["timestamp"][11:16] in (
        f"00:{m:02d}" for m in range(3, 40))]


def test_it_needs_attention_and_says_what_to_do(cam, show, site):
    run = Run(cam)
    run.minutes(0, 3)
    frozen(cam, show)
    run.minutes(3, 5)
    deliver(site, reports(run))
    attention = Attention(site.core)

    def listed(when):
        return [(i["cause"], i["severity"], i["text"], i["fix"])
                for g in attention.report(when)["nodes"] for i in g["issues"]]

    assert listed(T0 + 3 * M + timedelta(seconds=30)) == []
    assert listed(T0 + 5 * M) == [("picture_frozen", *TEXT["picture_frozen"])]


def test_an_older_core_takes_the_reports(cam, show, site, monkeypatch):
    """The rules of `sensor.health` as they were before ADR-0032, written out: a key, a state or a kind of name
    that they do not have would make such a core refuse the report, and the camera would look silent. It does refuse
    `sensor.lines`, which it does not know (ADR-0038), but that event alone, and for good: a "deferred" one would be
    offered again and again."""
    reported = [e for e in frozen_hour(cam, show).sent if e["event_type"].startswith("sensor.")]
    assert {e["event_type"] for e in reported} == {
        "sensor.health", "sensor.adapter", "sensor.zones", "sensor.lines"}
    with monkeypatch.context() as older:  # a core from before the number of zones refuses that event, not the zones
        older.setitem(EVENT_TYPES, "sensor.lines", {"count": "number", "points": "numbers"})
        refused = [e for e in reported if violation(e)]
    assert refused and all(set(e["metadata"]) == {"zones"} for e in refused)
    monkeypatch.delitem(EVENT_TYPES, "sensor.lines")
    for e in reported:
        got = site.core.ingest(json.dumps(e), made_at(e) + timedelta(seconds=2))
        assert got == ("rejected" if e["event_type"] == "sensor.lines" else "accepted")
    faults = [e for e in reported if e["metadata"].get("error")]
    assert len(faults) == 3
    for e in reported:
        if e["event_type"] == "sensor.health":
            m = e["metadata"]
            assert set(m) <= {"state", "error", "consecutive_failures", "started", "poll_ms"}
            assert m["state"] in {"ok", "degraded", "failed", "recovered", "disabled"}
            assert m["error"] is None or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,59}", m["error"])
            assert not e["quality"]["flags"]


def test_no_picture_checksum_or_score_leaves_the_check(cam, show, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    preview = tmp_path / "p.jpg"
    cam.config |= {"preview_path": str(preview), "preview_period_s": 0}
    run = Run(cam)
    run.minutes(0, 3)
    frozen(cam, show)
    run.minutes(3, 12)
    numbers = {str(n) for n in cam._frozen._held} | {f"{n:x}" for n in cam._frozen._held}
    wait_for(lambda: preview.with_name("p.jpg.tracks.json").exists())
    side = preview.with_name("p.jpg.tracks.json").read_text()
    assert set(json.loads(side)) <= {"version", "boxes", "at", "grid", "hours"} | set(cam._coverage.snapshot(T0))
    with pytest.raises(PictureFrozen) as raised:
        cam.poll(T0 + 11 * M)
    told = [json.dumps(run.sent), json.dumps(vars(cam.health)), side, caplog.text, str(raised.value)]
    assert len(numbers) > 1 and not any(n in text for n in numbers for text in told)
    assert str(raised.value) == "the camera keeps sending the same picture"
    assert not any(isinstance(v, np.ndarray) for v in vars(cam._frozen).values()), "nor is a picture held"
    assert {p.name.removesuffix(".tmp") for p in tmp_path.iterdir()} == {"p.jpg", "p.jpg.tracks.json"}
    cam.stop()
    assert list(tmp_path.iterdir()) == []
