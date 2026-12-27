"""Tests that kill the mutants of rf_baseline.py that the first tests let live (scripts/mutants_new_modules.py).
Synthetic numbers only; nothing here says anything about a radio."""
from datetime import datetime, timedelta, timezone

from signalweave_analytics import unusual_bands
from signalweave_analytics.rf_baseline import FIX, MIN_DAYS, MIN_DELTA_DB, MIN_READINGS, MIN_SPREAD_DB, K

NOW = datetime(2026, 12, 18, 14, 20, tzinfo=timezone.utc)
SINCE = NOW - timedelta(hours=1)


def rf(when, power, band="band-a", node="n1", flags=(), kind="rf.band_power"):
    e = {"event_type": kind, "node_id": node, "sensor_id": "rf", "timestamp": when.isoformat().replace("+00:00", "Z"),
         "metadata": {"band": band, "power_dbm": power}}
    if flags:
        e["quality"] = {"flags": list(flags)}
    return e


def hist(levels, *, hour=14, band="band-a", node="n1", flags=()):
    """One day per level (a number or a list of three), going back from yesterday; three readings an hour."""
    out = []
    for i, level in enumerate(levels, 1):
        for m, p in zip((10, 30, 50), level if isinstance(level, list) else [level] * 3, strict=True):
            out.append(rf(NOW.replace(hour=hour, minute=m) - timedelta(days=i), p, band, node, flags))
    return out


def new(power, n=3, band="band-a", node="n1", start=5):
    return [rf(NOW - timedelta(minutes=start + i), power, band, node) for i in range(n)]


def test_the_limits_are_the_documented_ones():
    assert (MIN_DAYS, MIN_READINGS, K, MIN_SPREAD_DB, MIN_DELTA_DB) == (7, 3, 4.0, 1.5, 6.0)
    assert "experimental" in FIX


def test_seven_days_and_three_readings_are_enough_and_one_fewer_is_not():
    assert unusual_bands(hist([-70.0] * 7) + new(-70.0), NOW)["status"] == "usual"
    assert unusual_bands(hist([-70.0] * 6) + new(-70.0), NOW)["status"] == "not_enough_data"
    assert unusual_bands(hist([-70.0] * 6) + new(-70.0), NOW, min_days=6)["status"] == "usual"
    assert unusual_bands(hist([-70.0] * 7) + new(-70.0, 2), NOW)["status"] == "not_enough_data"
    r = unusual_bands(hist([-70.0] * 7) + new(-70.0), NOW)
    assert r["cells"] == 1 and r["items"] == [] and r["experimental"] is True


def test_the_smallest_change_that_counts_is_six_dB_with_a_flat_history():
    flat = hist([-70.0] * 8)
    assert unusual_bands(flat + new(-64.0), NOW)["status"] == "unusual"  # exactly 6 dB
    assert unusual_bands(flat + new(-64.1), NOW)["status"] == "usual"
    assert unusual_bands(flat + new(-76.0), NOW)["items"][0]["direction"] == "quieter"
    assert unusual_bands(flat + new(-75.9), NOW)["status"] == "usual"
    item = unusual_bands(flat + new(-50.0), NOW)["items"][0]
    assert item == {"node": "n1", "band": "band-a", "direction": "louder", "delta_db": 20,
                    "text": "Band band-a is about 20 dB louder than usual for this hour (UTC).", "fix": FIX}


def test_a_noisy_history_widens_what_counts_as_unusual():
    # daily medians -72 -72 -70 -70 -70 -68 -68: median -70, MAD 2, spread 1.4826 * 2, four spreads is 11.86 dB
    noisy = hist([-72.0, -72.0, -70.0, -70.0, -70.0, -68.0, -68.0])
    assert unusual_bands(noisy + new(-58.6), NOW)["status"] == "usual"  # 11.4 dB
    r = unusual_bands(noisy + new(-57.6), NOW)  # 12.4 dB
    assert r["status"] == "unusual" and r["items"][0]["delta_db"] == 12
    assert unusual_bands(noisy + new(-82.4), NOW)["items"][0]["direction"] == "quieter"
    assert unusual_bands(noisy + new(-81.4), NOW)["status"] == "usual"


def test_the_daily_median_not_every_reading_makes_the_baseline():
    # one loud reading a day does not move a day's median; with all readings pooled the baseline would be -67
    levels = [[-70.0, -70.0, -40.0]] * 8
    assert unusual_bands(hist(levels) + new(-70.0), NOW)["status"] == "usual"
    assert unusual_bands(hist(levels) + new([-70.0, -70.0, -40.0][2]), NOW)["status"] == "unusual"


def test_only_rf_band_power_readings_with_a_real_number_and_a_band_count():
    good = hist([-70.0] * 8) + new(-70.0)
    junk = [rf(NOW - timedelta(minutes=2 + i / 10), 5, kind="rf.other") for i in range(6)]
    junk += [rf(NOW - timedelta(minutes=3), True),
            rf(NOW - timedelta(minutes=4), "loud"), rf(NOW - timedelta(minutes=6), None),
            rf(NOW - timedelta(minutes=7), 10)]
    junk[-2]["metadata"]["power_dbm"] = None
    junk[-1]["metadata"]["band"] = None
    junk += [{**rf(NOW - timedelta(minutes=8), 10), "metadata": {"power_dbm": 10}}] * 4  # no band at all
    assert unusual_bands(good + junk, NOW)["status"] == "usual"
    # a boolean is not a power: with False it would be 0 dBm (and True 1)
    assert unusual_bands(good + [rf(NOW - timedelta(minutes=9), False)] * 6, NOW)["status"] == "usual"
    assert unusual_bands(good + [rf(NOW - timedelta(minutes=9), 5)] * 6, NOW)["status"] == "unusual"  # an int counts
    assert unusual_bands(good + [rf(NOW - timedelta(minutes=9), -55.0)] * 6, NOW)["status"] == "unusual"


def test_readings_of_the_wrong_moment_are_not_evidence_even_at_the_edges():
    flat = hist([-70.0] * 8)
    assert unusual_bands(flat + new(-70.0, 2) + [rf(NOW, -70.0)], NOW)["status"] == "usual"  # exactly now is counted
    ahead = [rf(NOW + timedelta(seconds=1), -20.0)] * 5
    assert unusual_bands(flat + new(-70.0) + ahead, NOW)["status"] == "usual"  # a second ahead is not
    at_since = [rf(SINCE, -70.0)]  # exactly an hour before now: not in the newest hour
    assert unusual_bands(flat + new(-70.0, 2) + at_since, NOW)["status"] == "not_enough_data"  # two newest only
    old_new = [rf(SINCE, -70.0), rf(SINCE + timedelta(minutes=20), -70.0), rf(SINCE + timedelta(minutes=30), -70.0)]
    h13 = hist([-70.0] * 8, hour=13)
    assert unusual_bands(h13 + old_new, NOW)["status"] == "not_enough_data"  # 13:20 does not count: two remain
    assert unusual_bands(h13 + old_new + [rf(SINCE + timedelta(seconds=1), -70.0)], NOW)["status"] == "usual"
    # readings an hour and a half old are history of their own hour, never "newest"
    ninety = [rf(NOW - timedelta(minutes=90, seconds=i), -30.0) for i in range(3)]
    assert unusual_bands(hist([-70.0] * 8, hour=12) + ninety, NOW)["status"] == "not_enough_data"
    # a reading at the very start of the hour the window began in (13:00:00) is neither new nor history
    before = SINCE.replace(minute=0)
    newest = [rf(SINCE + timedelta(minutes=m), -70.0) for m in (10, 20, 30)]  # 13:30, 13:40, 13:50: hour 13
    six = hist([-70.0] * 6, hour=13)
    assert unusual_bands(six + [rf(before, -70.0)] + newest, NOW)["status"] == "not_enough_data"
    assert unusual_bands(six + [rf(before - timedelta(seconds=1), -70.0)] + newest, NOW)["status"] == "not_enough_data"
    yesterday = [rf(before - timedelta(days=7), -70.0)]  # a seventh day: now there is enough
    assert unusual_bands(six + yesterday + newest, NOW)["status"] == "usual"


def test_each_reading_is_compared_with_the_cell_of_its_own_hour():
    both = hist([-70.0] * 8, hour=13) + hist([-50.0] * 8, hour=14)
    spread = [rf(NOW.replace(hour=13, minute=m), -70.0) for m in (30, 40, 50)] + new(-50.0, 3, start=2)
    r = unusual_bands(both + spread, NOW)
    assert r["status"] == "usual" and r["cells"] == 2


def test_flags_split_or_drop_readings():
    flat = hist([-70.0] * 8)
    assert unusual_bands(flat + [rf(NOW - timedelta(minutes=5 + i), -40.0, flags=["overflow"]) for i in range(5)],
                         NOW)["status"] == "not_enough_data"
    assert unusual_bands(flat + [rf(NOW - timedelta(minutes=5 + i), -40.0, flags=["rate_suspect"]) for i in range(5)],
                         NOW)["status"] == "not_enough_data"
    # a flagged reading in the history is left out too: without them there are 6 days
    spoiled = hist([-70.0] * 6) + hist([-40.0] * 2, flags=["overflow"])
    assert unusual_bands(spoiled + new(-70.0), NOW)["status"] == "not_enough_data"
    # uncalibrated against uncalibrated is compared; against calibrated it is not
    unc = hist([-70.0] * 8, flags=["uncalibrated"])
    same_scale = [rf(NOW - timedelta(minutes=5 + i), -40.0, flags=["uncalibrated"]) for i in range(3)]
    mixed = unusual_bands(unc + same_scale, NOW)
    assert mixed["status"] == "unusual"
    assert unusual_bands(unc + new(-40.0), NOW)["status"] == "not_enough_data"
    assert unusual_bands(flat + [rf(NOW - timedelta(minutes=5 + i), -40.0, flags=["uncalibrated"]) for i in range(3)],
                         NOW)["status"] == "not_enough_data"
    other = hist([-70.0] * 8, flags=["clipped"])  # another flag does not make a reading untrusted
    assert unusual_bands(other + new(-40.0), NOW)["status"] == "unusual"


def test_one_card_per_node_and_band_the_larger_change_and_one_per_other_node_or_band():
    h13 = hist([-70.0] * 8, hour=13)
    h14 = hist([-70.0] * 8, hour=14)

    def at(hour, minutes, power):
        return [rf(NOW.replace(hour=hour, minute=m), power) for m in minutes]
    small_then_large = h13 + h14 + at(13, (30, 40, 50), -60.0) + at(14, (1, 5, 10), -45.0)
    r = unusual_bands(small_then_large, NOW)
    assert [(i["band"], i["delta_db"]) for i in r["items"]] == [("band-a", 25)] and r["cells"] == 2
    large_then_small = h13 + h14 + at(13, (30, 40, 50), -45.0) + at(14, (1, 5, 10), -60.0)
    assert [i["delta_db"] for i in unusual_bands(large_then_small, NOW)["items"]] == [25]
    equal = h13 + h14 + at(13, (30, 40, 50), -50.0) + at(14, (1, 5, 10), -50.0)
    assert [i["delta_db"] for i in unusual_bands(equal, NOW)["items"]] == [20]
    # another band and another node each get a card
    many = (hist([-70.0] * 8) + new(-50.0) + hist([-70.0] * 8, band="band-b") + new(-50.0, band="band-b")
            + hist([-70.0] * 8, node="n2") + new(-50.0, node="n2"))
    items = unusual_bands(many, NOW)["items"]
    assert [(i["node"], i["band"]) for i in items] == [("n1", "band-a"), ("n1", "band-b"), ("n2", "band-a")]
    # a quieter and a louder change of the same band: the larger one only
    both = h13 + h14 + at(13, (30, 40, 50), -80.0) + at(14, (1, 5, 10), -45.0)
    assert [(i["direction"], i["delta_db"]) for i in unusual_bands(both, NOW)["items"]] == [("louder", 25)]
    both = h13 + h14 + at(13, (30, 40, 50), -45.0) + at(14, (1, 5, 10), -80.0)
    assert [(i["direction"], i["delta_db"]) for i in unusual_bands(both, NOW)["items"]] == [("louder", 25)]


def test_when_two_hours_change_equally_the_earlier_hour_decides_the_direction():
    h13, h14 = hist([-70.0] * 8, hour=13), hist([-70.0] * 8, hour=14)
    now13 = [rf(NOW.replace(hour=13, minute=m), -50.0) for m in (30, 40, 50)]  # louder by 20
    now14 = [rf(NOW.replace(hour=14, minute=m), -90.0) for m in (1, 5, 10)]  # quieter by 20
    items = unusual_bands(h13 + h14 + now13 + now14, NOW)["items"]
    assert [(i["direction"], i["delta_db"]) for i in items] == [("louder", 20)]


def test_readings_taken_on_the_road_are_not_part_of_the_baseline():
    from datetime import datetime, timezone

    from signalweave_analytics import unusual_bands

    def reading(day, power, moving=None):
        return {"event_type": "rf.band_power", "node_id": "n", "timestamp": f"2026-01-{day:02d}T12:30:00Z",
                "quality": {"flags": []}, "metadata": {"band": "b", "power_dbm": power,
                                                       **({} if moving is None else {"moving": moving})}}

    now = datetime(2026, 1, 20, 13, tzinfo=timezone.utc)
    home = [reading(d, -60.0) for d in range(1, 11)]
    road = [{**reading(20, -20.0, True), "timestamp": f"2026-01-20T12:{m:02d}:00Z"} for m in (10, 20, 30)]
    assert unusual_bands(home + road, now)["status"] == "not_enough_data"
    standing = [{**e, "metadata": {**e["metadata"], "moving": False}} for e in road]
    assert unusual_bands(home + standing, now)["status"] == "unusual"
