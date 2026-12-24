"""Time handling across the features that share core's clock: regressions found by the audit (hv-time), and a seeded
cross-feature fuzz (below). All events are synthetic (provenance.synthetic = true).

Rules checked: durations are measured on core's receipt clock with `seconds_since` (a step back is never a stall), an
event timestamp (a claim by the node) is never read where receipt time is meant."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_events import make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
SET = {"adapters": {"cam": {"enabled": False}}}
_n = [0]


def at(s):
    return T0 + timedelta(seconds=s)


def put(core, node, sensor, kind, ts, received, meta, zone=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=ts, adapter="synthetic", synthetic=True,
                   event_id=f"xf-{_n[0]:08d}", metadata=meta, retention_category="long", zone=zone)
    return core.ingest(json.dumps(e.to_dict()), received)


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_a_command_published_before_a_step_back_is_published_again(core):
    """`due_commands` subtracted wall-clock datetimes: after core's clock stepped back, `published_at` was ahead of
    now, the difference was negative and a waiting command was not sent again until the clock caught up."""
    core.queue_command("n1", SET, at(0), "admin", ttl_s=3600)
    (cmd,) = core.due_commands(at(1))
    core.mark_published("n1", cmd["seq"], at(1))
    assert core.due_commands(at(10)) == []  # published 9 s ago: not yet
    back = at(1) - timedelta(hours=2)  # core's clock set back two hours
    assert [c["seq"] for c in core.due_commands(back)] == [cmd["seq"]]


def test_staleness_goes_by_receipt_not_by_the_nodes_clock(core):
    """`node_status` and `sensor_status` judged `stale` from the node's own timestamp: a node whose clock is an hour
    slow (but reports every minute) was always stale, and one whose clock is ahead was fresh while silent."""
    now = at(7200)
    status = {"remote_settings": True, "commands_refused": 0}
    # node a: clock one hour slow, reporting right now. node b: clock 10 minutes fast, last heard 2 hours ago
    put(core, "a", "a-supervisor", "node.status", now - timedelta(hours=1), now, status)
    put(core, "a", "cam", "sensor.health", now - timedelta(hours=1), now,
        {"state": "ok", "error": None, "consecutive_failures": 0})
    old = now - timedelta(hours=2)
    put(core, "b", "b-supervisor", "node.status", old + timedelta(minutes=10), old, status)
    put(core, "b", "cam2", "sensor.health", old + timedelta(minutes=10), old,
        {"state": "ok", "error": None, "consecutive_failures": 0})
    stale = {n["node_id"]: n["stale"] for n in core.node_status(now)}
    assert stale == {"a": False, "b": True}
    sensors = {v["node_id"]: v["stale"] for v in core.sensor_status(now).values()}
    assert sensors == {"a": False, "b": True}


# ====================================================================================================================
# The cross-feature fuzz. One seeded scenario drives ONE core (a file, reopened now and then) and the pure analytics
# with the same clock, which steps back and forward, jumps over clock changes of the configured zone, and stops in
# the gap of a spring-forward hour. Every step runs all of these features and checks invariants written here, without
# calling the code under test to compute them:
#   * nothing raises (a refusal the feature documents, ValueError and KeyError, is an answer, not a failure);
#   * no number that is a duration or a time left is negative, NaN or infinite;
#   * no time a feature reports about the PAST (everything but a deadline, an expiry or a node's own stamp) is after
#     the latest clock reading there has ever been (a record made before a step back may be ahead of `now`, but a
#     time nobody read from any clock is invented), and no digest window ends after `now`;
#   * the digest window is exactly `hours` UTC hours, whatever the zone does inside it;
#   * the weekly baseline is 7 x 24 and every date a learning-progress card names is not before today;
#   * the same question asked again at the same `now` gives the same answer, and so after a restart of core.
# `SW_TIME_FUZZ_SCENARIOS` changes the count (default 40).
# ====================================================================================================================
import math  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from signalweave_analytics import (  # noqa: E402
    arrivals_by_day,
    build_digest,
    hour_of_week_baseline,
    weather_effect_by_day,
)
from signalweave_analytics.progress import learning_progress  # noqa: E402
from signalweave_analytics.spans import day_periods, left_out  # noqa: E402
from signalweave_core import cameras  # noqa: E402
from signalweave_core import privacy_surface as ps  # noqa: E402
from signalweave_core.arrivals import arrivals, coverage_json  # noqa: E402
from signalweave_core.attention import Attention  # noqa: E402
from signalweave_core.service import TooManyCommands  # noqa: E402
from signalweave_core.walktest import WalkTests  # noqa: E402
from signalweave_edge.restart_guard import RestartGuard  # noqa: E402
from signalweave_events import format_ts, parse_ts  # noqa: E402
from test_digest import up  # noqa: E402

SCENARIOS = int(os.environ.get("SW_TIME_FUZZ_SCENARIOS", "24"))
STEPS = 28
ZONES = ["America/New_York", "Europe/London", "Australia/Sydney", "Asia/Kolkata", "America/St_Johns", "UTC"]
# Clock changes, written out here (UTC instants), so the jumps do not depend on zoneinfo: the spring-forward and
# fall-back of New York, London and Sydney in 2026 and the start of the next year's
CHANGES = [datetime(2026, 3, 8, 7, tzinfo=timezone.utc), datetime(2026, 3, 29, 1, tzinfo=timezone.utc),
           datetime(2026, 4, 4, 16, tzinfo=timezone.utc), datetime(2026, 10, 3, 16, tzinfo=timezone.utc),
           datetime(2026, 10, 25, 1, tzinfo=timezone.utc), datetime(2026, 11, 1, 6, tzinfo=timezone.utc)]
NODE_CLAIM = {"reported", "last_seen", "timestamp"}  # shown as the node stamped them
FUTURE_OK = NODE_CLAIM | {"ends", "until", "deadline", "expires", "applies", "complete_on", "first_result", "date"}
TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$")
DURATION = re.compile(r"(^|_)(s|seconds|seconds_left|minutes|waiting_s|remaining_s|age_s|since_s)$")
NODES = {"n1": ["cam", "gps"], "n2": ["cam"]}


def walk(x, now, path="", out=None):
    """Every (path, value) of a nested answer."""
    out = [] if out is None else out
    if isinstance(x, dict):
        for k, v in x.items():
            walk(v, now, f"{path}.{k}", out)
    elif isinstance(x, (list, tuple)):
        for i, v in enumerate(x):
            walk(v, now, f"{path}[{i}]", out)
    else:
        out.append((path, x))
    return out


def sane(answer, high, where):
    for path, v in walk(answer, high):
        key = path.rsplit(".", 1)[-1].split("[")[0]
        if isinstance(v, float) and not math.isfinite(v):
            raise AssertionError(f"{where}{path} is {v}")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and DURATION.search(key) and v < 0:
            raise AssertionError(f"{where}{path} is negative: {v}")
        if isinstance(v, str) and TS.match(v) and key not in FUTURE_OK:
            assert parse_ts(v) <= high + timedelta(seconds=1), f"{where}{path} = {v} is after every reading"


def vehicle_events(rng, last, tz_name):
    """Synthetic arrivals over the 50 days before `last`, most hours, with outage-free heartbeats; plain dicts as the
    analytics read them."""
    out, t = [], last - timedelta(days=50)
    n = 0
    while t < last:
        if rng.random() < 0.6:
            n += 1
            out.append({"event_type": "vision.vehicle.entered", "timestamp": format_ts(t), "node_id": "n1",
                        "sensor_id": "n1-cam", "zone": "z", "event_id": f"v{n}",
                        "metadata": {"track_id": f"t{n}"}})
        t += timedelta(minutes=rng.choice((20, 45, 90, 200)))
    return out


def jump(rng, now):
    kind = rng.choice(("tick", "tick", "tick", "gap", "back", "change", "gapchange", "far"))
    if kind == "tick":
        return now + timedelta(seconds=rng.randint(1, 900))
    if kind == "gap":
        return now + timedelta(minutes=rng.randint(16, 3 * 24 * 60))
    if kind == "back":
        return now - timedelta(seconds=rng.choice((2, 30, 700, 3600, 5 * 3600, 2 * 86400)))
    if kind == "far":
        return now + timedelta(days=rng.choice((8, 40)))
    c = rng.choice(CHANGES)  # land within two hours before a clock change, or just after it
    if kind == "gapchange":
        return c - timedelta(minutes=rng.randint(0, 59)) + timedelta(minutes=rng.choice((0, 30, 59, 61)))
    return c + timedelta(minutes=rng.randint(-100, 100))


def run_scenario(seed, tmp_path):
    rng = random.Random(seed)
    tz_name = ZONES[seed % len(ZONES)]
    tz = ZoneInfo(tz_name)
    db = str(tmp_path / f"core{seed}.db")
    core = CoreService(db, profile="production")
    guard_file = str(tmp_path / f"restarts{seed}")
    now = datetime(2026, 3, 1, 12, tzinfo=timezone.utc) + timedelta(hours=rng.randint(0, 24 * 40))
    evs_all = vehicle_events(rng, datetime(2026, 12, 1, tzinfo=timezone.utc), tz_name)
    seen_clock, told, high = None, [], now
    published: dict[tuple[str, int], datetime] = {}  # my own record of when each command was last published
    heard: dict[str, datetime] = {}  # my own record of when each node's status last arrived
    granted: dict[str, str] = {}  # node/sensor -> the deadline I was given
    shown_expired: set[tuple[str, str]] = set()  # (key, deadline) a view called expired
    walk_started: datetime | None = None
    walk_stopped = False
    nseq = 0
    try:
        for node, sensors in NODES.items():  # a first look at the world
            put(core, node, f"{node}-supervisor", "node.status", now, now, {"remote_settings": True,
                                                                              "commands_refused": 0})
            for s in sensors:
                put(core, node, s, "sensor.health", now, now, {"state": "ok", "error": None,
                                                                "consecutive_failures": 0})
        ps.clock(core, now - timedelta(minutes=1), advance=True)
        heard.update(dict.fromkeys(NODES, now))
        for step in range(STEPS):
            now = jump(rng, now)
            high = max(high, now)
            where = f"seed {seed} step {step} now {format_ts(now)}: "
            # -- what the nodes say (stamped by their own clocks, which are off)
            for node, sensors in NODES.items():
                if rng.random() < 0.7:
                    skew = timedelta(seconds=rng.choice((0, 0, -3600, -86400, 120, 600)))
                    put(core, node, f"{node}-supervisor", "node.status", now + skew, now,
                        {"remote_settings": True, "commands_refused": rng.choice((0, 0, 2))})
                    heard[node] = now
                    for s in sensors:
                        put(core, node, s, "sensor.health", now + skew, now,
                            {"state": rng.choice(("ok", "ok", "degraded", "failed")),
                             "error": None, "consecutive_failures": 0})
                if rng.random() < 0.3:
                    put(core, node, f"{node}-gps", "sensor.adapter", now, now,
                        {"adapter": "gps", "version": "1", "synthetic": True, "requires_hardware": False})
            answers: dict[str, object] = {}
            try:
                # -- attention, maintenance
                att = Attention(core)
                att.evaluate(now)
                if rng.random() < 0.3:
                    try:
                        att.maintain(rng.choice(list(NODES)), "", rng.choice((15, 240, 1440)), now, "ann")
                    except (KeyError, ValueError):
                        pass
                answers["attention"] = att.report(now)
                answers["maintenance"] = att.maintenance(now)
                # -- consent clock and sweep
                if rng.random() < 0.4:
                    node = rng.choice(list(NODES))
                    try:
                        got = ps.set_consent(core, node, f"{node}-gps", rng.choice(ps.CONSENT_DAYS), now, "ann")
                        granted[f"{node}/{node}-gps"] = got["ends"]
                    except ValueError:
                        pass
                swept = rng.random() < 0.5
                if swept:
                    ps.consent_sweep(core, now)
                answers["consents"] = ps.consents_view(core, now)
                for c in answers["consents"]["consents"]:
                    key, ends = f"{c['node_id']}/{c['sensor_id']}", c["ends"]
                    assert ends == granted[key] or ends == granted.get(key), where + "a deadline nobody granted"
                    if parse_ts(ends) <= now:
                        assert c["state"] != "active", where + f"{key} is active past its deadline {ends}"
                    if c["state"] == "active":
                        assert (key, ends) not in shown_expired, where + f"{key} came back to life ({ends})"
                    elif swept:  # a view the sweep has just latched (an unlatched one follows the clock, both ways)
                        shown_expired.add((key, ends))
                # -- retention
                if rng.random() < 0.25:
                    level = rng.choice(list(ps.LEVELS))
                    try:
                        prev = ps.level_preview(core, level, now)
                        ps.set_retention_level(core, level, now, "ann", confirm=True, expect=prev["count"],
                                               as_of=prev["as_of"])
                    except ValueError:
                        pass
                if rng.random() < 0.3:
                    day_ago = format_ts(now - timedelta(days=1))[:19]
                    recent = "SELECT COUNT(*) FROM events WHERE substr(received_at, 1, 19)>=?"  # kept by every level
                    before = core.db.execute(recent, (day_ago,)).fetchone()[0]
                    removed = core.apply_retention(now)
                    assert removed >= 0, where
                    if removed:
                        heard.clear()  # an older report may be what is left: my record no longer says which
                    assert core.db.execute(recent, (day_ago,)).fetchone()[0] == before, \
                        where + "the sweep removed what arrived in the last day"
                # -- walk test
                walks = WalkTests(core)
                if rng.random() < 0.3:
                    walks.start("n1", "cam", ["door", "gate"], now, "ann", now)
                    walk_started, walk_stopped = now, False
                if rng.random() < 0.15 and walks.stop("n1", "cam", now, "ann"):
                    walk_stopped = True
                if rng.random() < 0.5:
                    put(core, "n1", "cam", "vision.vehicle.entered", now - timedelta(seconds=rng.choice((0, 5, 400))),
                        now, {"track_id": f"w{step}"}, zone=rng.choice(("door", "gate")))
                answers["walks"] = walks.results(now, {("n1", "cam"): ["door", "gate"]})
                for w in answers["walks"]:
                    assert 0 <= w["seconds_left"] <= 300, where
                    if w["state"] == "running":  # my own clock reading of the start decides whether that can be
                        assert walk_started is not None and not walk_stopped, where + "a walk nobody started"
                        assert -1 <= (now - walk_started).total_seconds() < 300, where + "a walk past its time"
                # -- push commands and their results
                if rng.random() < 0.4:
                    try:
                        change = {"adapters": {"cam": {"enabled": rng.random() < 0.7}}}
                        nseq = core.queue_command(rng.choice(list(NODES)), change, now, "ann",
                                                  ttl_s=rng.choice((60, 3600, 86400)))
                    except (ValueError, TooManyCommands):
                        pass
                live = {(c["node_id"], c["seq"]): c["settings"]["adapters"] for c in core.commands(500)
                        if c["state"] == "pending" and parse_ts(c["expires"]) > now}
                waiting = list(live)
                due = core.due_commands(now)
                want = {k for k in waiting if published.get(k) is None or published[k] > now + timedelta(seconds=1)
                        or (now - published[k]).total_seconds() >= 30}
                offs = {k for k, s in live.items() if not any(c["enabled"] for c in s.values())}
                # one at a time, but an "off" does not wait, and no older "on" is left of its sensor
                want &= offs | {min(k for k in waiting if k[0] == node) for node in {n for n, _ in waiting}}
                assert not any(o[0] == k[0] and o < k and live[o].keys() & live[k].keys()
                               for k in offs for o in live.keys() - offs), where
                assert {(c["node_id"], c["seq"]) for c in due} == want, where + "commands due"
                for cmd in due:
                    if rng.random() < 0.7:
                        core.mark_published(cmd["node_id"], cmd["seq"], now)
                        published[cmd["node_id"], cmd["seq"]] = now
                answers["push"] = core.push_results()
                answers["commands"] = core.commands(20)
                for n in core.node_status(now):
                    if n["node_id"] in heard and n["stale"] is not None:
                        assert n["stale"] == ((now - heard[n["node_id"]]).total_seconds() > 900), where + "stale"
                # -- the supervisor's restart guard (the edge's clock is this same one)
                g = RestartGuard(guard_file)
                wait = g.begin(now)
                assert 0.0 <= wait <= 300.0 and math.isfinite(wait), where
                g.mark_started(now + timedelta(seconds=wait))
                assert g.recent(now + timedelta(seconds=wait)) >= 0
                if rng.random() < 0.5:
                    g.clean_stop()
                # -- digest, weekly baseline, learning progress (pure; the events are the ones up to now)
                evs = [e for e in evs_all if parse_ts(e["timestamp"]) <= now]
                if evs:
                    first = parse_ts(evs[0]["timestamp"]).astimezone(tz).date()
                    dg = build_digest(evs, tz, now=now, **up(now), first_day=first)
                    answers["digest"] = dg
                    start, end = parse_ts(dg["window"]["start"]), parse_ts(dg["window"]["end"])
                    assert end <= now and now - end < timedelta(hours=1), where + "digest window end"
                    assert end - start == timedelta(hours=24), where + "the window is 24 UTC hours"
                    hours = [parse_ts(h["start"]) for h in dg["hours"]]
                    assert all(b - a == timedelta(hours=1) for a, b in zip(hours, hours[1:], strict=False)), where
                    today = now.astimezone(tz).date()
                    daily = arrivals_by_day(evs, tz, last=today)
                    skip = left_out(up(now)["site"], day_periods(daily, tz), days=True) | {today.isoformat()}
                    base = hour_of_week_baseline(evs, tz, skip={today.isoformat()},
                                                 span=(min(daily), max(daily)) if daily else None)
                    assert len(base["all"]) == 7 and all(len(r) == 24 for r in base["all"]), where
                    card = learning_progress(daily=daily, skip=skip, baseline=base, today=today, tz=tz,
                                             weather=weather_effect_by_day(daily, {}, skip=skip))
                    answers["progress"] = card
                    # and what core itself stored, with every clock step in it
                    cameras.update(core, now)
                    got = arrivals(core, now - timedelta(days=35), now, tz, None)
                    assert not got.daily or max(got.daily) == today.isoformat() in got.skip, where
                    answers["coverage"] = said = coverage_json(got, tz)
                    if got.daily and min(got.daily) > (now - timedelta(days=34)).astimezone(tz).date().isoformat():
                        assert all(d["length_s"] <= 25 * 3600 for d in said["days"].values()), where
                    assert said["length_s"] == sum(h["length_s"] for row in said["hour_of_week"] for h in row), where
                    for path, v in walk(card, now):
                        if isinstance(v, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", v) and path.rsplit(".", 1)[-1] in (
                                "complete_on", "first_result"):
                            assert v >= today.isoformat(), f"{where}{path} = {v} is before today {today}"
            except (AssertionError, KeyboardInterrupt):
                raise
            except Exception as err:  # the invariant: nothing raises
                raise AssertionError(where + f"raised {type(err).__name__}: {err}") from err
            for name, a in answers.items():
                sane(a, high, where + name)
            # -- the same answer asked again, and after a restart of core (the reads that do not depend on a
            #    background run: the stored clocks and commands and the walk tests)
            def reads(c, now=now):
                return {"consents": ps.consents_view(c, now), "walks": WalkTests(c).results(
                    now, {("n1", "cam"): ["door", "gate"]}), "push": c.push_results(),
                    "maintenance": Attention(c).maintenance(now)}
            first_read = reads(core)
            assert json.dumps(first_read, sort_keys=True) == json.dumps(reads(core), sort_keys=True), where
            if rng.random() < 0.2:
                core.close()
                core = CoreService(db, profile="production")
                assert json.dumps(first_read, sort_keys=True) == json.dumps(reads(core), sort_keys=True), \
                    where + "differs after a restart"
            seen_clock = now
            told.append(nseq)
    finally:
        core.close()
    return seen_clock


@pytest.mark.parametrize("seed", range(SCENARIOS))
def test_cross_feature_clock_fuzz(seed, tmp_path):
    run_scenario(seed, tmp_path)


def test_lab_consent_expiry_is_judged_by_the_instant_not_by_the_text_of_the_clock(tmp_path):
    """`purge_expired` compared ISO strings in SQL: a `now` written in a zone west of UTC sorted before the stored
    UTC deadline, so an expired participant (and their observations) was kept; one east of UTC could purge early."""
    from signalweave_lab.consent import ConsentStore
    s = ConsentStore(str(tmp_path / "lab.db"))
    s.enroll("p1", ["address-randomisation"], consent_version="v1", days=1, now=T0)
    ends = T0 + timedelta(days=1)
    west, east = timezone(timedelta(hours=-10)), timezone(timedelta(hours=10))
    assert s.purge_expired((ends - timedelta(hours=1)).astimezone(east)) == 0  # an hour before: kept
    assert s.permitted("p1", "address-randomisation", (ends + timedelta(hours=1)).astimezone(west)) is False
    assert s.purge_expired((ends + timedelta(hours=1)).astimezone(west)) == 1  # an hour after: gone
    s.enroll("p2", ["address-randomisation"], consent_version="v1", days=1, now=T0)
    s.record("p2", "address-randomisation", "k", "v", T0 + timedelta(seconds=1))
    s.record("p2", "address-randomisation", "k", "w", T0 + timedelta(seconds=1, milliseconds=500))
    s.record("p2", "address-randomisation", "k", "x", T0 + timedelta(seconds=2))
    assert [v for _, _, v in s.export("p2")] == ["v", "w", "x"]  # in the order they happened, fraction or not
