"""Sweep by country (ADR-0047): the table, slicing, and the choices a radio offers by itself. All synthetic."""
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_sdr import SpectrumAdapter
from signalweave_adapter_sdr.spectrum import SyntheticIq
from signalweave_edge.config import EdgeConfig
from signalweave_edge.options import SensorOptions, sensors_and_options
from signalweave_events import parse_ts
from signalweave_events.commands import option_name_ok
from signalweave_events.privacy import LABEL
from signalweave_events.regions import _SPANS, COUNTRIES, PLANS, sweep_bands

T0 = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("region", [*COUNTRIES, *PLANS])
def test_every_region_gives_bands_whose_slices_cover_them(region):
    bands = sweep_bands(region)
    assert len({b["name"] for b in bands}) == len(bands)
    for band in bands:
        assert LABEL.fullmatch(band["name"])
        slices = band["slices"]
        assert all(b - a <= band["sample_rate"] * 0.75 + 1 for a, b in zip(slices, slices[1:], strict=False))
        assert abs(sum(slices) / len(slices) - band["center_hz"]) < 1


@pytest.mark.parametrize("region", ["XX", "us", "", None, 1, ["US"]])
def test_an_unknown_region_is_refused(region):
    with pytest.raises(ValueError):
        sweep_bands(region)


def test_a_country_is_searched_by_its_region():
    assert COUNTRIES["US"][1] == "americas" and sweep_bands("US") == sweep_bands("americas")
    names = [b["name"] for b in sweep_bands("US")]
    assert "mobile_600" in names and "short_902" in names and "short_868" not in names


class Recording:
    def __init__(self):
        self.tuned, self.seconds, self.loud = [], 0.0, 0.0

    def read(self, center_hz, sample_rate, n):
        self.tuned.append(center_hz)
        self.seconds += 0.1
        iq, overflow = SyntheticIq(seed=1).read(center_hz, sample_rate, n)
        return (iq * 100 if abs(center_hz - self.loud) < 1 else iq), overflow

    def close(self):
        pass


def test_the_loudest_slice_is_the_band_and_each_band_says_when_it_was_heard():
    source = Recording()
    a = SpectrumAdapter("s", "n", {"source": "soapy", "gain_db": 30, "bands": [
        {"name": "home", "center_hz": 1e8, "sample_rate": 2e6}], "sweep": {"gain_db": 30, "region": "US"}},
                       source=source)
    a._clock = lambda: source.seconds
    a._open = lambda: source
    source.blocking = False
    a.start()
    a.poll(T0)
    bands = sweep_bands("US")
    loud = bands[3]["slices"][1]
    source.loud, source.tuned = loud, []
    events = a.poll(T0 + timedelta(seconds=1))
    moved = {b["name"]: b["sample_rate"] / 8 if len(b["slices"]) == 1 else 0.0 for b in bands}  # the first pass
    assert source.tuned == [c - moved[b["name"]] for b in bands for c in b["slices"]]
    level = {e.metadata["band"]: e.metadata["power_dbm"] for e in events}
    assert level[bands[3]["name"]] > max(v for k, v in level.items() if k != bands[3]["name"]) + 20
    stamps = [parse_ts(e.timestamp) for e in events]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)


def offered(**block):
    cfg = EdgeConfig(node_id="n", adapters=[{"type": "sdr", "id": "sdr", "source": "synthetic", **block}])
    return SensorOptions(cfg).choices("n-sdr")


def test_a_radio_with_a_fixed_gain_offers_a_scan_for_every_region_with_nothing_prepared():
    choices = offered(gain_db=30, sweep={"for_s": 600, "gain_db": 40, "bands": [
        {"name": "x", "center_hz": 1e9, "sample_rate": 2e6}]})
    assert set(choices) == {"installed", *(f"scan-{plan}" for plan in PLANS)}
    assert all(option_name_ok(name) for name in choices)


@pytest.mark.parametrize("block", [{}, {"gain_db": "30"}, {"gain_db": True}])
def test_a_radio_without_a_fixed_gain_offers_no_scan(block):
    assert not offered(**block)


@pytest.mark.parametrize(("block", "offers"), [({"gain_db": 30}, True), ({}, False),
                                             ({"gain_db": 30, "scan": False}, False)])
def test_a_node_with_no_prepared_option_offers_the_scans_of_its_radio(block, offers):
    """What the node itself builds: found on a Pi, where a radio with a fixed gain offered nothing."""
    cfg = EdgeConfig(node_id="n", adapters=[{"type": "sdr", "id": "sdr", "source": "synthetic", **block}])
    options, adapters = sensors_and_options(cfg)
    assert [a.sensor_id for a in adapters] == ["n-sdr"]
    assert (options is not None) is offers
    if offers:
        assert options.sensors() == ["n-sdr"] and "scan-japan" in options.choices("n-sdr")


def test_a_chosen_scan_is_a_radio_that_sweeps_that_region():
    cfg = EdgeConfig(node_id="n", adapters=[{"type": "sdr", "id": "sdr", "source": "synthetic", "gain_db": 30}])
    radio = SensorOptions(cfg).build("n-sdr", "scan-japan")
    assert radio._sweep["bands"] == sweep_bands("japan") and radio._sweep["gain_db"] == 30


def test_the_server_lists_the_countries_for_the_page(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    auth = AuthStore(str(tmp_path / "auth.db"))
    auth.set_user("me", "password-for-tests-1", "admin")
    app = create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False)
    with TestClient(app, base_url="http://localhost") as client:
        client.post("/api/login", json={"username": "me", "password": "password-for-tests-1"},
                    headers={"x-signalweave": "1"})
        listed = client.get("/api/sweep").json()["countries"]
    assert ["US", "United States", "americas"] in listed and len(listed) == len(COUNTRIES)


@pytest.mark.parametrize("plan", PLANS)
def test_two_passes_hear_every_spot_of_every_band_of_a_region(plan):
    """What a pass leaves unheard, the middle of each slice, the next one hears; and no edge is left out."""
    source = Recording()
    a = SpectrumAdapter("s", "n", {"source": "soapy", "gain_db": 30, "sweep": {"gain_db": 30, "region": plan}},
                        source=source)
    bands, passes = sweep_bands(plan), []
    for number in (1, 2):
        a._sweeping, a._passes, source.tuned = True, number, []
        for band in bands:
            a._band(band, 4096, 1024)
        passes.append(source.tuned)
    at = 0
    for band in bands:
        half, spot = band["sample_rate"] / 2, 20e3
        count = len(band["slices"])
        one, two = passes[0][at:at + count], passes[1][at:at + count]
        at += count
        low, high = _SPANS[band["name"]]
        for hz in range(int(low * 1e6), int(high * 1e6) + 1, 5000):
            assert any(abs(hz - c) <= half and abs(hz - c) > spot for c in one + two), (band["name"], hz)


@pytest.mark.parametrize("block", [{"gain_db": 30, "scan": False}])
def test_a_node_owner_can_take_the_scan_away(block):
    assert not offered(**block)
