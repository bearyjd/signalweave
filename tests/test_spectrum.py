import sys
import types
from datetime import datetime, timedelta, timezone

import pytest

np = pytest.importorskip("numpy")

from signalweave_adapter_sdr.spectrum import SoapyIq, SpectrumAdapter, SyntheticIq, db, measure, power_spectrum
from signalweave_events import validate_event
from signalweave_events.privacy import violation

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def test_full_scale_tone_reads_zero_dbfs_at_the_right_bin():
    iq, _ = SyntheticIq(tones=[(250e3, 1.0)], noise=1e-6).read(0, 2e6, 1024 * 32)
    psd = power_spectrum(iq, 1024)
    assert abs(float(db(psd.sum()))) < 0.2
    assert abs((psd.argmax() - 512) * 2e6 / 1024 - 250e3) < 2e6 / 1024


def test_occupancy_follows_how_much_of_the_band_is_busy():
    quiet, _ = SyntheticIq().read(0, 2e6, 1024 * 64)
    busy, _ = SyntheticIq(tones=[(f, 0.05) for f in range(-400_000, 400_000, 2000)]).read(0, 2e6, 1024 * 64)
    q = measure(power_spectrum(quiet, 1024), 6)[2]
    b = measure(power_spectrum(busy, 1024), 6)[2]
    assert q < 0.02 and 0.35 < b < 0.45


def test_adapter_publishes_only_aggregates():
    a = SpectrumAdapter("sdr", "n", {"source": "synthetic", "period_s": 60})
    events = a.poll(T0)
    assert [e.event_type for e in events] == ["rf.band_power", "rf.spectrum"] * 2
    for e in events:
        assert validate_event(e.to_dict()) == [] and violation(e.to_dict()) is None
        assert e.quality["flags"] == ["uncalibrated"] and e.provenance["synthetic"] is True
    assert len(events[1].metadata["bins_dbm"]) == 128 and events[1].retention_category == "short"
    assert a.poll(T0 + timedelta(seconds=30)) == [] and a.poll(T0 + timedelta(seconds=60))


class FakeDevice:
    calls: list = []

    def __init__(self, args):
        self.overflowed = False

    def __getattr__(self, name):
        def record(*a, **k):
            FakeDevice.calls.append((name, a[:1]))
        return record

    def readStream(self, stream, buffs, n, timeoutUs=0):
        if not self.overflowed:
            self.overflowed = True
            return types.SimpleNamespace(ret=-4)
        buffs[0][:4096] = 0.1
        return types.SimpleNamespace(ret=4096)


def test_soapy_source_only_ever_uses_the_receive_direction(monkeypatch):
    fake = types.SimpleNamespace(Device=FakeDevice, SOAPY_SDR_RX="rx", SOAPY_SDR_TX="tx",
                                 SOAPY_SDR_CF32="CF32", SOAPY_SDR_OVERFLOW=-4)
    monkeypatch.setitem(sys.modules, "SoapySDR", fake)
    FakeDevice.calls = []
    iq, overflow = SoapyIq(gain_db=20).read(433e6, 2e6, 20_000)
    assert len(iq) == 20_000 and overflow
    directions = [a[0] for name, a in FakeDevice.calls
                  if name in ("setGain", "setupStream", "setSampleRate", "setFrequency")]
    assert directions == ["rx"] * 4
    assert FakeDevice.calls[-1][0] == "deactivateStream"
