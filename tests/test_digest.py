"""Outage-aware hourly check, the 24 h digest and the hour-of-week baseline with hours left out.

The property tests compare the code with a brute-force reference that walks real UTC hours and never builds a local
hour from a date, so a daylight-saving or clock-step slip in either shows up as a difference."""
import random
from datetime import date, datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

import pytest
from signalweave_analytics import Spans, build_digest, hour_of_week_baseline, incomplete_days, outages
from signalweave_analytics.digest import hour_floor, hour_report
from signalweave_events import format_ts

UTC = timezone.utc
H = timedelta(hours=1)
M = timedelta(minutes=1)
ZONES = ["UTC", "America/New_York", "Europe/London", "Asia/Kolkata", "America/St_Johns", "Australia/Sydney"]
# days near a clock change in some of the zones
CENTRES = [date(2026, 3, 8), date(2026, 3, 29), date(2026, 10, 25), date(2026, 11, 1), date(2026, 4, 5),
           date(2026, 10, 4), date(2026, 6, 15)]


def ev(kind, t, node="n1", track=None, sensor="s1", state=None, zone="z"):
    m = {}
    if state:
        m["state"] = state
    if track:
        m["track_id"] = track
    return {"event_type": kind, "timestamp": format_ts(t), "node_id": node, "sensor_id": sensor, "zone": zone,
            "event_id": f"{kind}-{t.isoformat()}-{track}-{zone}", "metadata": m}


def beats(first, last, every=10 * M, sensor="n1-cam", node="n1", state="ok"):
    out, t = [], first
    while t <= last:
        out.append(ev("sensor.health", t, node=node, sensor=sensor, state=state))
        t += every
    return out


# ---- the reference outage rule, kept here as it was before it became one function -----------------------------------
def old_incomplete_days(events, tz, now, suffix="-cam", max_gap=timedelta(minutes=30)):
    from signalweave_events import parse_ts
    out = set()

    def mark(a, b):
        first, last = a.astimezone(tz).date(), b.astimezone(tz).date()
        out.update((first + timedelta(i)).isoformat() for i in range((last - first).days + 1))
    down, seen, bs = {}, {}, set()
    for e in sorted(events, key=lambda e: parse_ts(e["timestamp"])):
        if e["event_type"] != "sensor.health" or not e["sensor_id"].endswith(suffix):
            continue
        sid = (e.get("node_id"), e["sensor_id"])
        t, state = parse_ts(e["timestamp"]), e["metadata"]["state"]
        if sid in bs and t - seen[sid] > max_gap:
            mark(seen[sid], t)
        seen[sid] = t
        if state == "ok":
            bs.add(sid)
        if state in ("ok", "recovered"):
            if sid in down:
                mark(down.pop(sid), t)
        else:
            down.setdefault(sid, t)
            mark(t, t)
    for start in down.values():
        mark(start, now)
    for sid in bs:
        if now - seen[sid] > max_gap:
            mark(seen[sid], now)
    mark(now, now)
    return out


def random_health(rng, first, last):
    """Heartbeats with silent stretches and failures; returns (events, truth) where truth is the list of
    (start, end) in which the camera was not counting, written down while generating."""
    events, truth, t, prev = [ev("sensor.health", first, sensor="n1-cam", state="ok")], [], first + 10 * M, first
    while t <= last:
        r = rng.random()
        if r < 0.02:  # silent for 31 to 300 minutes: truth runs from the last beat on
            gap = timedelta(minutes=rng.randint(31, 300))
            if prev is not None:
                truth.append((prev, t + gap))
            t += gap
        elif r < 0.035:  # reports failure, later recovers
            gap = timedelta(minutes=rng.randint(10, 200))
            events.append(ev("sensor.health", t, sensor="n1-cam", state="failed"))
            events.append(ev("sensor.health", t + gap, sensor="n1-cam", state="recovered"))
            truth.append((t, t + gap))
            prev = t + gap
            t += gap + 10 * M
        else:
            events.append(ev("sensor.health", t, sensor="n1-cam", state="ok"))
            prev = t
            t += 10 * M
    return events, truth


def test_outages_give_the_same_days_as_before_the_refactor():
    for seed in range(60):
        rng = random.Random(seed)
        tz = ZoneInfo(rng.choice(ZONES))
        first = datetime.combine(rng.choice(CENTRES) - timedelta(10), datetime.min.time(), UTC)
        health, _ = random_health(rng, first, first + timedelta(days=12))
        rng.shuffle(health)  # the order of arrival must not matter
        now = first + timedelta(days=12, hours=rng.randint(0, 30))
        assert incomplete_days(health, tz, now=now) == old_incomplete_days(health, tz, now)


# ---- the span test ----------------------------------------------------------------------------------------------
def test_spans_hits():
    t0 = datetime(2026, 1, 5, 10, tzinfo=UTC)
    s = Spans([(t0 + 20 * M, t0 + 40 * M)])
    assert s.hits(t0, t0 + H) and not s.hits(t0 + H, t0 + 2 * H) and not s.hits(t0 - H, t0)
    assert not s.hits(t0 + 40 * M, t0 + 100 * M)  # it ended exactly when this hour began
    assert Spans([(t0 + 5 * M, t0 + 5 * M)]).hits(t0, t0 + H)  # a failure report is a moment inside the hour
    assert not Spans([(t0 + H, t0 + H)]).hits(t0, t0 + H)  # on the next hour's first instant
    assert Spans([(t0 + H, t0 + H)]).hits(t0 + H, t0 + 2 * H)
    assert Spans([(t0 + 50 * M, t0 + 10 * M)]).spans == [(t0 + 50 * M, t0 + 50 * M)]  # never a negative stretch
    assert not Spans().hits(t0, t0 + H)


# ---- reference for the hourly check -------------------------------------------------------------------------------
def ref_bad(spans, u):
    return any(a < u + H and (b > u or (a == b and a >= u)) for a, b in spans)


def ref_count(events, u):
    from signalweave_events import parse_ts
    return len({(e["node_id"], e["metadata"].get("track_id") or e["event_id"]) for e in events
                if e["event_type"] == "vision.vehicle.entered" and u <= parse_ts(e["timestamp"]) < u + H})


def ref_report(events, tz, start, hours, spans, first_day, min_days, thr):
    out = []
    for k in range(hours):
        u = start + k * H
        loc = u.astimezone(tz)
        if ref_bad(spans, u):
            out.append(("incomplete", ref_count(events, u), None))
            continue
        hist, w = [], u - H
        while w.astimezone(tz).date() >= first_day:  # walk back one real hour at a time
            lw = w.astimezone(tz)
            if (lw.date() < loc.date() and lw.weekday() == loc.weekday() and lw.hour == loc.hour and not lw.fold
                    and not ref_bad(spans, w)):
                hist.append(ref_count(events, w))
            w -= H
        n = ref_count(events, u)
        if len(hist) < min_days:
            out.append(("insufficient_data", n, None))
            continue
        med = median(hist)
        mad = median(abs(x - med) for x in hist) or 1.0
        score = 0.6745 * (n - med) / mad
        out.append(("normal" if abs(score) < thr else "unusual_high" if score > 0 else "unusual_low", n,
                    [round(max(0.0, med - thr * mad / 0.6745), 1), round(med + thr * mad / 0.6745, 1)]))
    return out


def world(seed):
    rng = random.Random(seed)
    tz = ZoneInfo(rng.choice(ZONES))
    centre = rng.choice(CENTRES)
    now = datetime.combine(centre, datetime.min.time(), UTC) + timedelta(hours=rng.randint(0, 47),
                                                                         minutes=rng.randint(0, 59))
    first = now - timedelta(days=rng.choice([10, 21, 35]))
    health, truth = random_health(rng, first, now - 5 * M) if rng.random() < 0.8 else ([], [])
    cars = []
    t = first
    while t < now:
        # busier in the day, busier on weekdays; sometimes a whole quiet stretch whatever the cause
        rate = (0.6 if 7 <= t.astimezone(tz).hour < 20 else 0.1) * (0.5 if t.astimezone(tz).weekday() > 4 else 1)
        for _ in range(sum(rng.random() < rate / 4 for _ in range(4))):
            tr = f"t{rng.randint(0, 10**6)}"
            when = t + timedelta(minutes=rng.randint(0, 59), seconds=rng.randint(0, 59))
            cars.append(ev("vision.vehicle.entered", when, track=tr, zone="a"))
            if rng.random() < 0.3:  # the same visit seen again in another zone
                cars.append(ev("vision.vehicle.entered", when + timedelta(seconds=20), track=tr, zone="b"))
            if rng.random() < 0.7:
                cars.append(ev("vision.vehicle.exited", when + timedelta(minutes=rng.randint(1, 90)), track=tr))
        t += H
    return rng, tz, now, first, health, truth, cars


@pytest.mark.parametrize("seed", range(40))
def test_hourly_report_against_the_reference(seed):
    rng, tz, now, first, health, truth, cars = world(seed)
    events = cars + health
    rng.shuffle(events)
    out_list = outages(health, now=now)
    # the rule agrees with what the generator wrote down (every stretch it wrote is covered)
    got = Spans((a, b) for _, _, a, b in out_list)
    for a, b in truth:
        assert got.hits(a + 1 * M, a + 2 * M) or b - a < 3 * M or a > now - 31 * M  # a silence still too young to judge
    first_day = min(e_t.astimezone(tz).date() for e_t in [first])
    min_days = rng.choice([1, 3])
    end = hour_floor(now, tz)
    start = end - 24 * H
    spans = list(got.spans)
    rep = hour_report(events, tz, start=start, hours=24, spans=got, first_day=first_day, min_days=min_days)
    ref = ref_report(events, tz, start, 24, [(a, min(b, now)) for a, b in spans], first_day, min_days, 3.5)
    assert [(r["status"], r["count"], r.get("expected")) for r in rep] == ref
    # the whole digest agrees with the hours it lists
    d = build_digest(events, tz, now=now, outage_list=out_list, first_day=first_day, min_days=min_days)
    assert d["hours"] == rep and d["window"]["end"] == format_ts(end)
    assert d["arrivals"] == sum(r[1] for r in ref)
    assert d["counts"]["incomplete"] == sum(r[0] == "incomplete" for r in ref)
    # no incomplete hour is ever unusual, and an unusual hour is never inside a down stretch
    for h in d["unusual"]:
        u = datetime.fromisoformat(h["start"].replace("Z", "+00:00"))
        assert not ref_bad(spans, u)


def test_window_is_24_real_hours_on_dst_days():
    ny = ZoneInfo("America/New_York")
    for now, n_local in [(datetime(2026, 3, 8, 12, 20, tzinfo=ny), 24), (datetime(2026, 11, 1, 12, 20, tzinfo=ny), 23)]:
        d = build_digest([], ny, now=now.astimezone(UTC), outage_list=[], first_day=None)
        locals_ = [h["local"] for h in d["hours"]]
        assert len(locals_) == 24 and d["window"]["hours"] == 24
        assert len(set(locals_)) == n_local  # 24 real hours: 24 labels, or 23 when one is repeated
        end = datetime.fromisoformat(d["window"]["end"].replace("Z", "+00:00"))
        assert end == now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    # the repeated hour appears twice with the same label, once for each pass
    d = build_digest([], ny, now=datetime(2026, 11, 1, 12, 20, tzinfo=ny).astimezone(UTC), outage_list=[],
                     first_day=None)
    assert [h["local"] for h in d["hours"]].count("2026-11-01 01:00") == 2
    d = build_digest([], ny, now=datetime(2026, 3, 8, 12, 20, tzinfo=ny).astimezone(UTC), outage_list=[],
                     first_day=None)
    assert "2026-03-08 02:00" not in [h["local"] for h in d["hours"]]  # the hour that never happened


def test_hour_floor_in_half_hour_zones_and_exactly_on_the_hour():
    kol, stj = ZoneInfo("Asia/Kolkata"), ZoneInfo("America/St_Johns")
    now = datetime(2026, 1, 5, 10, 20, 30, 123456, tzinfo=UTC)
    assert hour_floor(now, kol) == datetime(2026, 1, 5, 9, 30, tzinfo=UTC)  # 15:00 in Kolkata
    assert hour_floor(now, stj) == datetime(2026, 1, 5, 9, 30, tzinfo=UTC)  # 06:50 local, hour from 06:00
    assert hour_floor(datetime(2026, 1, 5, 10, tzinfo=UTC), UTC) == datetime(2026, 1, 5, 10, tzinfo=UTC)


# ---- the claim itself: quiet because the camera was down is not unusual, and does not teach the baseline ------------
def history(tz, days, per_hour, hour=9, tracks=0):
    """`per_hour` arrivals in the `hour` o'clock of every local day, for `days` days before 2026-01-14."""
    out = []
    for i in range(days):
        d = date(2026, 1, 14) - timedelta(i + 1)
        base = datetime(d.year, d.month, d.day, hour, tzinfo=tz).astimezone(UTC)
        for j in range(per_hour):
            out.append(ev("vision.vehicle.entered", base + timedelta(minutes=j), track=f"x{i}-{j}{tracks}"))
    return out


def test_quiet_hours_are_unusual_only_when_the_camera_was_up():
    tz = UTC
    now = datetime(2026, 1, 14, 12, 5, tzinfo=UTC)  # a Wednesday: the 9 o'clock hour is in the window
    cars = history(tz, 20, 6)
    first_day = date(2025, 12, 20)
    base = dict(now=now, first_day=first_day)
    hb_all = beats(now - 25 * H, now)
    up = build_digest(cars + hb_all, tz, outage_list=outages(hb_all, now=now), **base)
    nine = next(h for h in up["hours"] if h["local"].endswith("09:00"))
    assert nine["count"] == 0 and nine["status"] == "unusual_low" and nine["expected"][0] <= 6 <= nine["expected"][1]
    assert up["counts"]["unusual_low"] >= 1 and up["gaps"] == []
    # the same quiet, with the camera silent from 08:30 to 10:30
    lo, hi = now.replace(hour=8, minute=30), now.replace(hour=10, minute=30)
    hb = [b for b in hb_all if not lo < b_time(b) < hi]
    down = build_digest(cars + hb, tz, outage_list=outages(hb, now=now), **base)
    nine = next(h for h in down["hours"] if h["local"].endswith("09:00"))
    assert nine["status"] == "incomplete"
    assert all(h["status"] != "unusual_low" for h in down["hours"] if h["local"][-5:-3] in ("08", "09", "10"))
    assert down["counts"]["incomplete"] == 3 and down["gaps"][0]["sensor_id"] == "n1-cam"
    assert any("not judged" in line and "left out of the typical values" in line for line in down["lines"])


def b_time(e):
    return datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00"))


def test_down_hours_do_not_poison_the_baseline_and_the_rest_of_the_day_still_counts():
    tz = UTC
    cars = history(tz, 28, 6) + history(tz, 28, 2, hour=15)  # 6 at 9 o'clock, 2 at 15 o'clock, every day
    # the camera was down on three of the four Wednesdays (Jan 7, Dec 31, Dec 24) from 9:00 to 9:30: nothing counted
    down = [(datetime(2026, 1, 14, 9, tzinfo=UTC) - timedelta(days=k), datetime(2026, 1, 14, 9, 30, tzinfo=UTC)
             - timedelta(days=k)) for k in (7, 14, 21)]
    cars = [c for c in cars if not any(a <= b_time(c) < b for a, b in down)]
    span = ("2025-12-17", "2026-01-13")
    plain = hour_of_week_baseline(cars, tz, span=span, min_days=1)
    aware = hour_of_week_baseline(cars, tz, span=span, min_days=1, outages=Spans(down))
    assert plain["all"][2][9] == 0  # the old rule trusts the three silent hours: "Wednesday 9 o'clock is quiet"
    assert aware["all"][2][9] == 6 and aware["cell_days"]["all"][2][9] == 1 and aware["outage_hours"]["all"][2][9] == 3
    assert aware["all"][2][15] == 2 and aware["cell_days"]["all"][2][15] == 4  # the rest of those days still count
    assert aware["outage_hours"]["all"][2][15] == 0
    # with the usual three days required the cell is not known, rather than a guess
    assert hour_of_week_baseline(cars, tz, span=span, outages=Spans(down))["all"][2][9] is None
    # other weekdays are untouched
    assert aware["all"][3][9] == plain["all"][3][9] == 6


# ---- the baseline against a walk over real hours --------------------------------------------------------------------
def ref_baseline(events, tz, first, last, spans, skip, min_days):
    """(cell values, days behind, hours lost to outages) by walking UTC hours."""
    from signalweave_events import parse_ts
    vals = {}
    lost = {}
    w = datetime.combine(first, datetime.min.time(), tz).astimezone(UTC) - 2 * H
    while w.astimezone(tz).date() <= last:
        lw = w.astimezone(tz)
        if lw.date() >= first and not lw.fold and lw.date().isoformat() not in skip:
            key = (lw.weekday(), lw.hour)
            if ref_bad(spans, w):
                lost[key] = lost.get(key, 0) + 1
            else:
                n = len({(e["node_id"], e["metadata"].get("track_id") or e["event_id"]) for e in events
                         if e["event_type"] == "vision.vehicle.entered" and w <= parse_ts(e["timestamp"]) < w + H})
                vals.setdefault(key, []).append(n)
        w += H
    return vals, lost


@pytest.mark.parametrize("seed", range(25))
def test_baseline_against_the_reference(seed):
    rng, tz, now, first, health, truth, cars = world(seed + 100)
    got = Spans((a, min(b, now)) for _, _, a, b in outages(health, now=now))
    f, last = (first.astimezone(tz).date() + timedelta(1)), now.astimezone(tz).date() - timedelta(1)
    skip = {last.isoformat()} if rng.random() < 0.5 else set()
    min_days = rng.choice([1, 2, 3])
    out = hour_of_week_baseline(cars, tz, skip=skip, min_days=min_days, span=(f.isoformat(), last.isoformat()),
                                outages=got)
    vals, lost = ref_baseline(cars, tz, f, last, list(got.spans), skip, min_days)
    for wd in range(7):
        for h in range(24):
            v = vals.get((wd, h), [])
            assert out["cell_days"]["all"][wd][h] == len(v), (wd, h)
            assert out["all"][wd][h] == (median(v) if len(v) >= min_days else None), (wd, h)
            assert out["outage_hours"]["all"][wd][h] == lost.get((wd, h), 0), (wd, h)


# ---- clock steps and gaps -------------------------------------------------------------------------------------------
def test_a_clock_step_back_does_not_make_an_outage():
    t0 = datetime(2026, 1, 5, 8, tzinfo=UTC)
    first = beats(t0, t0 + 3 * H)
    stepped = beats(t0 + 2 * H, t0 + 5 * H)  # the node's clock went back an hour: the same times again
    now = t0 + 5 * H + 5 * M
    assert outages(first + stepped, now=now) == []
    assert outages(list(reversed(first + stepped)), now=now) == []


def test_a_clock_step_forward_looks_like_a_gap_and_is_marked_incomplete():
    t0 = datetime(2026, 1, 5, 8, tzinfo=UTC)
    series = beats(t0, t0 + H) + beats(t0 + 3 * H, t0 + 4 * H)  # three hours skipped
    found = outages(series, now=t0 + 4 * H + 5 * M)
    assert len(found) == 1 and found[0][2:] == (t0 + H, t0 + 3 * H)


def test_an_outage_that_is_still_open_runs_to_now_and_a_future_end_is_clipped():
    t0 = datetime(2026, 1, 5, 8, tzinfo=UTC)
    now = t0 + 6 * H
    series = beats(t0, t0 + H)
    found = outages(series, now=now)
    assert found[0][2:] == (t0 + H, now)
    d = build_digest([], UTC, now=now, outage_list=found + [("n1", "n1-cam", now, now + 10 * H)], first_day=None)
    assert d["gaps"][0]["minutes"] <= 24 * 60 and d["counts"]["incomplete"] >= 5


def test_a_long_downtime_marks_every_hour_and_names_the_sensor():
    now = datetime(2026, 1, 14, 12, 5, tzinfo=UTC)
    series = beats(now - 40 * H, now - 30 * H)  # silent since before the window began
    d = build_digest(history(UTC, 20, 6) + series, UTC, now=now, outage_list=outages(series, now=now),
                     first_day=date(2025, 12, 20))
    assert d["counts"]["incomplete"] == 24 and d["unusual"] == [] and d["counts"]["unusual_low"] == 0
    assert d["gaps"] == [{"node_id": "n1", "sensor_id": "n1-cam", "incomplete_hours": 24, "minutes": 24 * 60}]


def test_texts_are_fixed_templates_and_no_free_text_reaches_them():
    now = datetime(2026, 1, 14, 12, 5, tzinfo=UTC)
    d = build_digest([], UTC, now=now, outage_list=[], first_day=None)
    assert d["lines"][0].startswith("Arrivals: 0 in the 24 hours from 2026-01-13T12:00:00Z to 2026-01-14T12:00:00Z")
    assert "Typical stay: no completed visit to time." in d["lines"]
    assert d["counts"]["insufficient_data"] == 24 and "Hours with too little history to judge: 24." in d["lines"]
    assert "does not" not in " ".join(d["lines"])


def test_the_sentence_gives_the_window_in_site_time_with_its_offset():
    now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)  # the clocks went back in the night
    line = build_digest([], ZoneInfo("Europe/Berlin"), now=now, outage_list=[], first_day=now.date())["lines"][0]
    assert line == "Arrivals: 0 in the 24 hours from 2026-10-24 14:00+02:00 to 2026-10-25 13:00+01:00."


def test_history_skips_the_hour_that_never_happened_and_counts_the_repeated_hour_once():
    ny = ZoneInfo("America/New_York")
    # spring forward, 2026-03-08: Sundays at 02:00 have 4 arrivals, except that day, which has no 02:00 at all
    cars = [ev("vision.vehicle.entered", datetime(2026, 3, d, 2, tzinfo=ny).astimezone(UTC), track=f"s{d}-{j}")
            for d in (1, 15) for j in range(4)]
    now = datetime(2026, 3, 15, 6, 30, tzinfo=ny).astimezone(UTC)
    d = build_digest(cars, ny, now=now, outage_list=[], first_day=date(2026, 3, 1), min_days=1)
    two = next(h for h in d["hours"] if h["local"] == "2026-03-15 02:00")
    assert two["count"] == 4 and two["status"] == "normal" and two["typical"] == 4  # history: Mar 1 only, never Mar 8
    # fall back, 2026-11-01: 3 arrivals in the first pass of 01:00 and 3 in the second. The hour's value is 3, not 6.
    first_pass = datetime(2026, 11, 1, 1, 10, tzinfo=ny)
    second_pass = first_pass.replace(fold=1)
    assert second_pass.astimezone(UTC) - first_pass.astimezone(UTC) == H
    cars = [ev("vision.vehicle.entered", p.astimezone(UTC) + j * M, track=f"f{p.fold}-{j}")
            for p in (first_pass, second_pass) for j in range(3)]
    now = datetime(2026, 11, 8, 6, 30, tzinfo=ny).astimezone(UTC)
    d = build_digest(cars, ny, now=now, outage_list=[], first_day=date(2026, 11, 1), min_days=1)
    one = next(h for h in d["hours"] if h["local"] == "2026-11-08 01:00")
    assert one["typical"] == 3


def test_digest_does_not_claim_camera_data_it_never_saw():
    now = datetime(2026, 1, 14, 12, 5, tzinfo=UTC)
    d = build_digest([], UTC, now=now, outage_list=[], first_day=None)
    text = " ".join(d["lines"])
    assert "Every hour had camera data" not in text and "No camera reports seen" in text
    assert d["camera_report_hours"] == 0
    cars = history(UTC, 14, 3)  # arrivals but no heartbeat at all
    d = build_digest(cars, UTC, now=now, outage_list=[], first_day=date(2025, 12, 30))
    assert "Every hour had camera data" not in " ".join(d["lines"]) and d["camera_report_hours"] == 0
    # heartbeats in every hour of the window: the claim is a count of measured hours
    hb = beats(now - 30 * H, now)
    d = build_digest(hb, UTC, now=now, outage_list=outages(hb, now=now), first_day=None)
    assert d["camera_report_hours"] == 24 and "Camera heartbeats seen in 24 of 24 hours." in d["lines"]
    # heartbeats in half the window only (no outage found as the silence is before the first beat)
    hb = beats(now - 12 * H, now)
    d = build_digest(hb, UTC, now=now, outage_list=outages(hb, now=now), first_day=None)
    assert d["camera_report_hours"] == 12 and "Camera heartbeats seen in 12 of 24 hours." in d["lines"]
