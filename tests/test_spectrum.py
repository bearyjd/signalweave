import importlib.util
import json
import logging
import os
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from signalweave_adapter_sdr import spectrum
from signalweave_adapter_sdr.spectrum import (
    SoapyIq,
    SpectrumAdapter,
    SyntheticIq,
    db,
    held_blocks,
    measure,
    power_spectrum,
    repeat_structure,
    undo_repeats,
)
from signalweave_events import validate_event
from signalweave_events.privacy import violation
from signalweave_sdk import Reason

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
    fake_soapy(monkeypatch, FakeDevice)
    FakeDevice.calls = []
    iq, overflow = SoapyIq(gain_db=20).read(433e6, 2e6, 20_000)
    assert len(iq) == 20_000 and overflow
    directions = [a[0] for name, a in FakeDevice.calls
                  if name in ("setGain", "setupStream", "setSampleRate", "setFrequency")]
    assert directions == ["rx"] * 4
    assert [name for name, _ in FakeDevice.calls[-2:]] == ["deactivateStream", "closeStream"]


class FixedIq:
    """The same stream for a band on every read, so that how much is asked for does not change it."""

    def __init__(self, make=None):
        self.make = make or (lambda rate: SyntheticIq(tones=[(250e3, 0.05)], seed=3).read(0, rate, 300_000)[0])
        self.streams: dict = {}
        self.reads: list[int] = []

    def read(self, center_hz, sample_rate, n):
        self.reads.append(n)
        if (center_hz, sample_rate) not in self.streams:
            self.streams[center_hz, sample_rate] = self.make(sample_rate)
        return self.streams[center_hz, sample_rate][:n].copy(), False

    def close(self):
        pass


class RepeatingIq:
    """Test only: every sample of `inner` k times, the first `phase` of those cut off."""

    def __init__(self, inner, k: int, phase: int):
        self.inner, self.k, self.phase = inner, k, phase
        self.reads: list[int] = []

    def read(self, center_hz, sample_rate, n):
        self.reads.append(n)
        iq, overflow = self.inner.read(center_hz, sample_rate, (n + self.phase) // self.k + 1)
        return np.repeat(iq, self.k)[self.phase:self.phase + n], overflow

    def close(self):
        pass


def poll(source, **config):
    adapter = SpectrumAdapter("sdr", "n", {"period_s": 60, **config}, source=source)
    return adapter, adapter.poll(T0)


@pytest.mark.parametrize("k, phase", [(k, p) for k in (2, 3, 4, 8) for p in (0, k - 1)])
def test_repeated_samples_are_removed_and_flagged(k, phase):
    source = RepeatingIq(FixedIq(), k, phase)
    adapter, got = poll(source)
    _, want = poll(FixedIq())
    assert [e.event_type for e in got] == [e.event_type for e in want] and len(got) == 4
    for g, w in zip(got, want, strict=True):
        assert g.quality == {"score": 0.8, "flags": ["uncalibrated", "rate_corrected"]}
        assert validate_event(g.to_dict()) == [] and violation(g.to_dict()) is None
        assert set(g.metadata) == set(w.metadata)
        for key, value in w.metadata.items():
            if key in ("power_dbm", "noise_floor_dbm", "bins_dbm"):
                assert np.allclose(g.metadata[key], value, rtol=0, atol=0.05), key  # phase > 0 costs a sample
            else:
                assert g.metadata[key] == value
    n = 1024 * 64
    assert source.reads == [n, n * k] * 2  # one retry per band
    assert adapter.health.resource["repeat_factor"] == k
    source.reads.clear()
    assert adapter.poll(T0 + timedelta(seconds=60)) and source.reads == [n * k] * 2  # learned


def test_factor_changes_are_logged_once_per_band_and_forgotten_when_the_stream_recovers(caplog, logged):
    source = RepeatingIq(FixedIq(), 4, 0)
    with caplog.at_level(logging.WARNING, logger="signalweave.sdr"):
        adapter, _ = poll(source)
        adapter.poll(T0 + timedelta(seconds=60))
        assert len(logged("signalweave.sdr")) == 2  # one for each of the two bands
        source.k = 1
        events = adapter.poll(T0 + timedelta(seconds=120))
        assert len(logged("signalweave.sdr")) == 4
    assert all(e.quality == {"score": 1.0, "flags": ["uncalibrated"]} for e in events)
    assert "repeat_factor" not in adapter.health.resource


def noise(n=65536, scale=1.0, seed=0):
    rng = np.random.default_rng(seed)
    return (scale * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)


@pytest.mark.parametrize("stream", [
    noise(),
    SyntheticIq(tones=[(250e3, 0.5)]).read(0, 2e6, 65536)[0],
    np.full(65536, 0.1, np.complex64),
    # low-level noise in 1 LSB steps: many equalities by chance, no structure
    (np.round(noise(scale=0.45)) / 2048).astype(np.complex64),
], ids=["noise", "tone", "constant", "quantised"])
def test_ordinary_streams_are_left_alone(stream):
    assert repeat_structure(stream) == (1, 0, False)
    _, events = poll(FixedIq(lambda rate: stream))
    assert events and all(e.quality == {"score": 1.0, "flags": ["uncalibrated"]} for e in events)


def test_the_quantised_case_really_has_chance_equalities():
    q = np.round(noise(scale=0.45))
    assert 0.25 < (q[1:] == q[:-1]).mean() < 0.6


def test_repeats_with_a_slip_are_reported_and_not_decimated(monkeypatch):
    broken = np.delete(np.repeat(noise(20_000, 0.01), 4), 32_769)[:65536]  # one sample lost mid-buffer
    assert repeat_structure(broken) == (1, 0, True)
    seen = []
    monkeypatch.setattr(spectrum, "power_spectrum", lambda iq, fft: seen.append(len(iq)) or power_spectrum(iq, fft))
    adapter, events = poll(FixedIq(lambda rate: broken))
    assert seen == [65536] * 2
    assert all(e.quality == {"score": 0.5, "flags": ["uncalibrated", "rate_suspect"]} for e in events)
    assert all(violation(e.to_dict()) is None for e in events)
    assert "repeat_factor" not in adapter.health.resource


def test_too_few_distinct_samples_is_an_error():
    class Growing(FixedIq):  # 4-fold at first, 16-fold on the retry
        def read(self, center_hz, sample_rate, n):
            self.reads.append(n)
            return np.repeat(noise(n // 2, 0.01), 4 if len(self.reads) == 1 else 16)[:n], False

    with pytest.raises(TimeoutError):
        poll(Growing(), averages=16)


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


def fake_soapy(monkeypatch, device):
    fake = types.SimpleNamespace(Device=device, SOAPY_SDR_RX="rx", SOAPY_SDR_TX="tx", SOAPY_SDR_CF32="CF32",
                                 SOAPY_SDR_OVERFLOW=-4, SOAPY_SDR_TIMEOUT=-1, SOAPY_SDR_ERROR=3, SOAPY_SDR_WARNING=4,
                                 SOAPY_SDR_INFO=6, SOAPY_SDR_SSI=9, setLogLevel=lambda level: None,
                                 registerLogHandler=lambda handler: None)
    monkeypatch.setitem(sys.modules, "SoapySDR", fake)
    return fake


SERIAL = "0123456789abcdef" * 2  # made up


class TalkingDriver:
    """How SoapySDR 0.8.1 logs: from INFO on until told otherwise, to its own handler (here `printed`) unless one is
    registered, and back to its own when a second one replaces the first."""

    def __init__(self, monkeypatch, fails=False):
        self.level, self.handler, self.printed, self.registered = 6, None, [], 0
        driver = self

        class Device(FakeDevice):
            def __init__(self, args):
                driver.say(6, f"found serial={SERIAL}")  # while it looks for radios, so before one is open
                driver.say(3, f"bladerf_open_with_devinfo() returned -7 for {SERIAL[:8]}..{SERIAL[-8:]}, no device")
                driver.say(4, f"label [{SERIAL}]")
                driver.say(9, "0")
                driver.say(6, f"bladerf_get_serial() = {SERIAL}")
                if fails:
                    raise RuntimeError(f"no match for driver=bladerf,serial={SERIAL}")
        self.module = fake_soapy(monkeypatch, Device)
        self.module.setLogLevel = lambda level: setattr(self, "level", level)
        self.module.registerLogHandler = self.register

    def register(self, handler):
        self.registered += 1
        self.handler = handler if self.registered == 1 else None

    def say(self, level, message):
        if level <= self.level or level == 9:
            self.handler(level, message) if self.handler else self.printed.append(message)


def test_the_radios_serial_number_is_not_logged_and_errors_are(monkeypatch, caplog, logged):
    driver = TalkingDriver(monkeypatch)
    SoapyIq()
    SoapyIq()  # as after a fault
    assert driver.printed == [] and SERIAL[:8] not in caplog.text and SERIAL[-8:] not in caplog.text
    assert [r.levelname for r in logged("signalweave.sdr")] == ["ERROR", "WARNING"] * 2
    assert "bladerf_open_with_devinfo() returned -7" in caplog.text and "no device" in caplog.text


def test_a_warning_while_the_serial_number_is_read_is_logged_without_its_text(monkeypatch, caplog):
    driver = TalkingDriver(monkeypatch)

    def info(self):
        driver.say(4, "eeprom of AB-CD-EF is old")
        return {"serial": "AB-CD-EF"}
    driver.module.Device.getHardwareInfo = info
    SoapyIq()
    driver.say(4, "AB-CD-EF again")
    assert "AB-CD-EF" not in caplog.text
    assert "a message left out" in caplog.text and "[removed] again" in caplog.text


def test_no_other_code_of_ours_asks_soapysdr_for_radios_before_it_is_quiet():
    root = Path(__file__).resolve().parents[1]
    users = [p for d in ("apps", "adapters", "packages", "scripts") for p in (root / d).rglob("*.py")
             if "SoapySDR.Device" in p.read_text()]
    assert {p.name for p in users} == {"spectrum.py", "pi_quickstart.py"}
    for p in users:
        text = p.read_text()
        assert -1 < text.find("SoapySDR.setLogLevel(") < text.find("SoapySDR.Device"), p.name


def test_an_error_that_names_the_radio_is_raised_without_its_serial_number(monkeypatch):
    TalkingDriver(monkeypatch, fails=True)
    a = SpectrumAdapter("sdr", "n", {"source": "soapy"})
    with pytest.raises(RuntimeError, match="the radio cannot be opened") as caught:
        for _ in range(500):
            a.poll(T0)
            time.sleep(0.01)
    assert SERIAL not in str(caught.value) and "driver=" not in str(caught.value)
    later = spectrum._to_raise_later(OSError(Reason(f"serial={SERIAL} went away")))  # what a read raises
    assert SERIAL not in str(later) and "[removed]" in str(later) and isinstance(later.args[0], Reason)


@pytest.mark.parametrize("text", ["tuning to 915000000 Hz failed", "bladerf_sync_rx() returned Operation timed out",
                                  "rate 20000000.000000 is out of range", "USB serial permission denied",
                                  "bladerf_get_serial() returned -7"])
def test_an_ordinary_driver_message_stays_as_it_is(text):
    assert spectrum.without_serials(text) == text


@pytest.mark.parametrize("text", [
    "Radio serial number is 01234567", "serial=PORCH", "serial: 01234567", "USB serial no. 0123", "[serial 0123-4567]",
    "calibration file serial (0123ab) does not match device serial (4567cd)", "opened 0x0123456789abcdef",
    "serials differ: wanted 01234567, found 89012345"])
def test_a_serial_number_is_found_however_the_driver_words_it(text):
    left = spectrum.without_serials(text)
    assert "[removed]" in left and not any(x in left for x in ("0123", "4567", "89012", "PORCH"))


def test_the_serial_number_of_the_radio_in_use_is_removed_wherever_it_stands(monkeypatch):
    monkeypatch.setattr(spectrum, "_known", set())

    class Device(FakeDevice):
        def getHardwareInfo(self):
            return {"serial": "ROOFTOP7"}
    fake_soapy(monkeypatch, Device)
    assert "rooftop7" in spectrum.without_serials("device rooftop7 went away")
    SoapyIq()
    SoapyIq("driver=x,serial=BASEMENT,y=1")
    assert spectrum.without_serials("device rooftop7 went away, basement too") == (
        "device [removed] went away, [removed] too")


def test_a_driver_in_a_directory_of_its_own(monkeypatch, tmp_path):
    monkeypatch.setenv("SOAPY_SDR_ROOT", "")  # put back afterwards
    seen = []

    class Device(FakeDevice):
        def __init__(self, args):
            seen.append(os.environ["SOAPY_SDR_ROOT"])
    fake_soapy(monkeypatch, Device)
    SpectrumAdapter("sdr", "n", {"driver_root": str(tmp_path)})._open()
    assert seen == [str(tmp_path)]
    gone = SpectrumAdapter("sdr", "n", {"driver_root": str(tmp_path / "gone")})  # the node and its other sensors start
    with pytest.raises(FileNotFoundError, match="driver_root"):
        gone._open()
    for bad in ("opt/radio", 5):
        with pytest.raises(ValueError, match="full path"):
            SpectrumAdapter("sdr", "n", {"driver_root": bad})


def slow_device(clock, timeouts):
    """Each read takes 200 ms; the first `timeouts` of them bring nothing."""
    class Device(FakeDevice):
        reads = 0

        def readStream(self, stream, buffs, n, timeoutUs=0):
            clock.now += timeoutUs / 1e6
            Device.reads += 1
            if Device.reads <= timeouts:
                return types.SimpleNamespace(ret=-1)
            buffs[0][:8192] = 0.1
            return types.SimpleNamespace(ret=8192)

    return Device


def test_soapy_read_waits_through_empty_reads(monkeypatch):
    clock = Clock()
    fake_soapy(monkeypatch, slow_device(clock, 5))
    monkeypatch.setattr(spectrum, "time", clock)
    iq, overflow = SoapyIq().read(915e6, 2e6, 20_000)
    assert len(iq) == 20_000 and not overflow


@pytest.mark.parametrize("n, rate, limit", [(65536, 2e6, 2.0), (1_000_000, 1e6, 5.0)])
def test_soapy_read_gives_up_at_the_deadline(monkeypatch, n, rate, limit):
    clock = Clock()
    FakeDevice.calls = []
    fake_soapy(monkeypatch, slow_device(clock, float("inf")))
    monkeypatch.setattr(spectrum, "time", clock)
    with pytest.raises(TimeoutError):
        SoapyIq().read(915e6, rate, n)
    assert limit <= clock.now < limit + 0.3
    assert [name for name, _ in FakeDevice.calls[-2:]] == ["deactivateStream", "closeStream"]


def stalls_when_retuned(clock):
    """A SoapySDR device as measured on a bladeRF 2.0 micro: a stream that has been read keeps running
    until it is closed (deactivating does not stop it), and setting the sample rate meanwhile wedges
    the device: every stream from then on, also a new one, delivers a part of a read (61976 samples,
    as seen) and then nothing."""
    class Stream:
        running, left = False, None  # None: not stalled

    class Device(FakeDevice):
        open_streams: list = []
        wedged = False  # sticks: closing the stream afterwards does not undo it
        tuned_beside_a_stream = False

        def __init__(self, args):
            self.streams = Device.open_streams
            self.streams.clear()

        def setSampleRate(self, *a):
            Device.tuned_beside_a_stream |= bool(self.streams)
            Device.wedged |= any(stream.running for stream in self.streams)

        def setFrequency(self, *a):
            Device.tuned_beside_a_stream |= bool(self.streams)

        def setupStream(self, *a):
            self.streams.append(Stream())
            return self.streams[-1]

        def closeStream(self, stream):
            self.streams.remove(stream)

        def readStream(self, stream, buffs, n, timeoutUs=0):
            assert stream in self.streams
            stream.running = True
            if Device.wedged and stream.left is None:
                stream.left = 61976
            give = min(n, 4096) if stream.left is None else min(n, 4096, stream.left)
            if not give:
                clock.now += timeoutUs / 1e6
                return types.SimpleNamespace(ret=-1)
            if stream.left is not None:
                stream.left -= give
            buffs[0][:give] = 0.1
            return types.SimpleNamespace(ret=give)

    return Device


def test_soapy_reads_do_not_stall_when_the_band_changes_between_them(monkeypatch):
    clock = Clock()
    device = stalls_when_retuned(clock)
    fake_soapy(monkeypatch, device)
    monkeypatch.setattr(spectrum, "time", clock)
    source = SoapyIq()
    for center_hz, rate in ((915e6, 5e6), (915e6, 5e6), (433.92e6, 2e6), (915e6, 5e6)):
        iq, _ = source.read(center_hz, rate, 262_144)
        assert len(iq) == 262_144
        assert device.open_streams == []  # nothing keeps streaming between reads
    source.close()
    source.close()
    assert device.open_streams == []
    assert not device.tuned_beside_a_stream


def failing_device(failing):
    """A device whose next call of `failing` raises. It notes the streams set up and closed."""
    class Device(FakeDevice):
        armed, made, closed = True, [], []

        def fail(self, name):
            if name == failing and Device.armed:
                Device.armed = False
                raise RuntimeError(f"{name} failed")

        def setupStream(self, *a):
            self.fail("setupStream")
            Device.made.append(object())
            return Device.made[-1]

        def activateStream(self, stream):
            self.fail("activateStream")

        def closeStream(self, stream):
            Device.closed.append(stream)
            self.fail("closeStream")

        def readStream(self, stream, buffs, n, timeoutUs=0):
            assert stream is Device.made[-1] and stream not in Device.closed
            buffs[0][:4096] = 0.1
            return types.SimpleNamespace(ret=4096)

    return Device


def test_soapy_source_has_no_stream_to_close_after_setup_fails(monkeypatch):
    device = failing_device("setupStream")
    fake_soapy(monkeypatch, device)
    source = SoapyIq()
    with pytest.raises(RuntimeError, match="setupStream failed"):
        source.read(915e6, 2e6, 20_000)
    source.close()
    assert device.closed == []
    assert len(source.read(915e6, 2e6, 20_000)[0]) == 20_000


@pytest.mark.parametrize("then", ["close", "read"])
def test_soapy_stream_that_fails_to_activate_is_closed_once(monkeypatch, then):
    device = failing_device("activateStream")
    fake_soapy(monkeypatch, device)
    source = SoapyIq()
    with pytest.raises(RuntimeError, match="activateStream failed"):
        source.read(915e6, 2e6, 20_000)
    if then == "close":
        source.close()
    else:
        assert len(source.read(915e6, 2e6, 20_000)[0]) == 20_000
    assert device.closed == device.made  # each stream once


def test_soapy_stream_that_fails_to_close_is_not_closed_or_read_again(monkeypatch):
    device = failing_device("closeStream")
    fake_soapy(monkeypatch, device)
    source = SoapyIq()
    with pytest.raises(RuntimeError, match="closeStream failed"):
        source.read(915e6, 2e6, 20_000)
    source.close()
    assert device.closed == device.made[:1]
    assert len(source.read(915e6, 2e6, 20_000)[0]) == 20_000


@pytest.mark.parametrize("broken", [("deactivateStream",), ("closeStream",), ("deactivateStream", "closeStream")])
def test_a_failing_cleanup_does_not_replace_the_error_of_the_read(monkeypatch, broken):
    class Device(FakeDevice):
        calls_made: list = []

        def activateStream(self, stream):
            raise RuntimeError("activate failed")

        def deactivateStream(self, stream):
            self.end("deactivateStream")

        def closeStream(self, stream):
            self.end("closeStream")

        def end(self, name):
            Device.calls_made.append(name)
            if name in broken:
                raise RuntimeError(f"{name} failed")

    fake_soapy(monkeypatch, Device)
    with pytest.raises(RuntimeError, match="activate failed"):
        SoapyIq().read(915e6, 2e6, 20_000)
    assert Device.calls_made == ["deactivateStream", "closeStream"]


def test_a_failing_deactivate_keeps_the_measurement_once_the_stream_is_closed(monkeypatch, caplog):
    class Device(FakeDevice):
        closed = 0

        def deactivateStream(self, stream):
            raise RuntimeError("deactivate failed")

        def closeStream(self, stream):
            Device.closed += 1

    fake_soapy(monkeypatch, Device)
    with caplog.at_level(logging.WARNING, logger="signalweave.sdr"):
        iq, _ = SoapyIq().read(915e6, 2e6, 20_000)
    assert len(iq) == 20_000 and Device.closed == 1
    assert "deactivating the SDR stream failed" in caplog.text


def test_rate_check_script_reports_the_structure_and_no_samples(monkeypatch, capsys):
    class Repeating(FakeDevice):
        def readStream(self, stream, buffs, n, timeoutUs=0):
            buffs[0][:n] = np.repeat(noise(n // 4, 0.01), 4)
            return types.SimpleNamespace(ret=n)

    fake_soapy(monkeypatch, Repeating)
    FakeDevice.calls = []
    path = Path(__file__).resolve().parents[1] / "scripts" / "sdr_rate_check.py"
    spec = importlib.util.spec_from_file_location("sdr_rate_check", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.main([]) == 0
    out = capsys.readouterr().out
    records = [json.loads(line) for line in out.splitlines()]
    assert [r["step"] for r in records] == ["read"] * 3 + ["adapter_poll"]
    for r in records[:3]:
        assert (r["samples"], r["factor"], r["phase"], r["overflow"]) == (262144, 4, 0, False)
        assert r["run_lengths_first_64"] == {"4": 64} and r["runs_not_multiple_of_mode"] == 0
    assert records[3]["repeat_factor"] == 4 and "rate_corrected" in records[3]["events"][0]["quality"]["flags"]
    assert len(out) < 4000  # aggregates only
    assert script.main(["--strict", "--msps", "1"]) == 1
    strict = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(strict) == 3 and strict[-1]["stream_check"] == "fail"
    assert strict[0]["missing_samples"] is None and not strict[0]["clean_read"]
    used = {name for name, _ in FakeDevice.calls}
    assert used <= {"setSampleRate", "setFrequency", "setupStream", "activateStream", "deactivateStream",
                    "closeStream", "getHardwareInfo"}


def clipped_tone(period, n=300_000, amplitude=20.0):
    """A CW tone at fs/period, driven so far past full scale that each quadrant is one flat run of
    period / 4 samples: the same picture as a clean (period / 4)-fold repetition."""
    x = amplitude * np.exp(2j * np.pi * (np.arange(n) % period + 0.5) / period)
    return (np.clip(x.real, -1, 1) + 1j * np.clip(x.imag, -1, 1)).astype(np.complex64)


@pytest.mark.parametrize("period", [8, 12, 16])
def test_a_clipped_tone_is_never_decimated(period):
    stream = clipped_tone(period)
    factor, phase, _ = repeat_structure(stream[:65536])
    assert (factor, phase) == (1, 0)
    _, events = poll(FixedIq(lambda rate: stream))
    assert events and all("rate_corrected" not in e.quality["flags"] for e in events)


def four_fold(*lost):
    return np.delete(np.repeat(noise(20_000, 0.01), 4), list(lost))[:65536]


@pytest.mark.parametrize("stream", [
    four_fold(32_769, 32_770),  # two copies of one group: the gcd of the distances drops to 2
    four_fold(32_769, 40_001),  # one copy of each of two groups
    np.delete(np.repeat(noise(40_000, 0.01), 2), 32_769)[:65536],  # 2-fold: the repeat share is only one half
    np.repeat(noise(4096, 0.01), 32)[:65536],  # more repeats than can be undone
], ids=["4x-lost-2-of-a-group", "4x-lost-2-apart", "2x-slip", "32x"])
def test_repeats_that_cannot_be_undone_are_suspect(stream):
    assert repeat_structure(stream) == (1, 0, True)
    _, events = poll(FixedIq(lambda rate: stream))
    assert all(e.quality == {"score": 0.5, "flags": ["uncalibrated", "rate_suspect"]} for e in events)


def test_a_recording_too_short_for_the_longer_read_is_reported_not_failed(tmp_path):
    n = 1024 * 64
    path = tmp_path / "short.cf32"
    np.repeat(noise(n // 2, 0.01), 4)[:n + 1000].tofile(path)  # one measurement, not four
    adapter = SpectrumAdapter("sdr", "n", {"source": "file", "path": str(path), "period_s": 60})
    for i in range(2):
        events = adapter.poll(T0 + timedelta(seconds=60 * i))
        assert len(events) == 4  # both bands
        assert all(e.quality == {"score": 0.5, "flags": ["uncalibrated", "rate_suspect"]} for e in events)
    assert "repeat_factor" not in adapter.health.resource


def tone_in_noise(n=300_000, seed=3):
    return SyntheticIq(tones=[(250e3, 0.05)], seed=seed).read(0, 2e6, n)[0]


def pad(x, cut=0, real=508, held=1524):
    """Blocks of `real` samples, each followed by its last one `held` more times; `cut` samples dropped
    from the front. The defaults are what was measured on the radio: period 2032, runs of 1525."""
    blocks = x[: len(x) // real * real].reshape(-1, real)
    return np.concatenate([blocks, np.repeat(blocks[:, -1:], held, axis=1)], axis=1).ravel()[cut:]


class HeldIq:
    def __init__(self, inner, cut=0):
        self.inner, self.cut, self.reads = inner, cut, []

    def read(self, center_hz, sample_rate, n):
        self.reads.append(n)
        iq, _ = self.inner.read(center_hz, sample_rate, ((n + self.cut) // 2032 + 2) * 508)
        return pad(iq, self.cut)[:n], True  # the radio also reported overflow

    def close(self):
        pass


# where the buffer starts: at a block, 443 real samples before the first run (1 MSPS), 1460 samples of a
# run (2 MSPS), and 30 samples of a run, which is too short to be taken for one
CUTS = {"aligned": 0, "partial-real": 64, "run-1460": 572, "run-30": 2002}


@pytest.mark.parametrize("cut", CUTS.values(), ids=CUTS)
@pytest.mark.parametrize("length", [65536, 262144, 260_100])
def test_held_blocks_give_back_exactly_the_real_samples(cut, length):
    x = tone_in_noise()
    stream = pad(x, cut)[:length]
    clean, factor, suspect, period = undo_repeats(stream)
    assert (factor, suspect, period) == (4, False, 2032)
    first = min(cut, 507)  # inside a run, the one value left of it is the block's last real sample
    assert np.array_equal(clean, x[first:first + len(clean)])
    assert abs(len(clean) - length / 4) <= 508


def test_the_measured_numbers_are_reproduced():
    stream = pad(tone_in_noise(), 572)[:262144]
    assert abs(float((stream[1:] == stream[:-1]).mean()) - 0.75) < 0.001
    changes = np.flatnonzero(stream[1:] != stream[:-1]) + 1
    runs = np.diff(np.concatenate(([0], changes, [len(stream)])))
    assert runs[0] == 1460 and np.bincount(runs[runs >= 64]).argmax() == 1525


@pytest.mark.parametrize("cut", CUTS.values(), ids=CUTS)
def test_adapter_measures_a_held_block_stream_like_the_plain_one(cut):
    source = HeldIq(FixedIq(), cut)
    adapter, got = poll(source)
    _, want = poll(FixedIq())
    n = 1024 * 64
    assert source.reads == [n, n * 4 + 2032] * 2 and adapter.health.resource["repeat_factor"] == 4
    for g, w in zip(got, want, strict=True):
        assert g.quality == {"score": 0.5, "flags": ["uncalibrated", "overflow", "rate_corrected"]}
        assert violation(g.to_dict()) is None
        for key, value in w.metadata.items():  # up to a block of offset and one frame less than the plain read
            if key in ("power_dbm", "noise_floor_dbm"):
                assert abs(g.metadata[key] - value) < 0.1, key
            elif key == "bins_dbm":
                off = np.abs(np.subtract(g.metadata[key], value))
                assert off.max() < 1.5 and off.mean() < 0.35  # a later stretch of the stream: the noise differs
            elif key == "occupancy":
                assert abs(g.metadata[key] - value) < 0.005
            else:
                assert g.metadata[key] == value
    source.reads.clear()
    assert adapter.poll(T0 + timedelta(seconds=60)) and source.reads == [n * 4 + 2032] * 2


def test_held_blocks_of_weak_quantised_noise_and_of_another_factor():
    weak = (np.round(noise(100_000, 1.2)) / 2048).astype(np.complex64)  # neighbours often equal by chance
    clean, factor, suspect, period = undo_repeats(pad(weak)[:262144])
    assert (factor, suspect, period) == (4, False, 2032) and abs(len(clean) - 65536) <= 1024
    x = noise(100_000, 0.01)
    clean, factor, suspect, period = undo_repeats(pad(x, real=200, held=200)[:65536])
    assert (factor, suspect, period) == (2, False, 400) and np.array_equal(clean, x[: len(clean)])


def gaps(x, spans, level=None):
    """`x` with each (start, length) span frozen at `level`, or at the sample before it."""
    y = x.copy()
    for start, length in spans:
        y[start:start + length] = y[start - 1] if level is None else level
    return y


def irregular(level):
    rng = np.random.default_rng(1)
    spans, at = [], 100
    while at < 60_000:
        length = int(rng.integers(64, 3000))
        spans.append((at, length))
        at += length + int(rng.integers(50, 900))
    return gaps(noise(65536, 0.01), spans, level)


def regular(level=None, x=None, start=508, length=1524, period=2032):
    x = noise(65536, 0.01) if x is None else x
    return gaps(x, [(s, min(length, len(x) - s)) for s in range(start, len(x), period)], level)


ONLY_PARTLY = {
    "irregular-zero-gaps": irregular(0),
    "irregular-constant-gaps": irregular(0.1 + 0.1j),
    "irregular-held-gaps": irregular(None),
    "regular-zero-gaps": regular(0),  # keyed to silence at exactly the same duty
    "regular-constant-gaps": regular(0.1 + 0.1j),
    "regular-but-not-a-whole-factor": regular(length=1200),
    "one-block-shifted": np.concatenate([pad(noise(40_000, 0.01))[:30_000], pad(noise(40_000, 0.01, 1))[1000:]]),
    "stops-half-way": np.concatenate([pad(noise(40_000, 0.01))[:32_512], noise(33_024, 0.01, 2)]),
    "starts-half-way": np.concatenate([noise(33_024, 0.01, 2), pad(noise(40_000, 0.01))[:32_512]]),
    "one-run-lost": gaps(noise(65536, 0.01), [(s, 1524) for s in range(508, 65536, 2032) if s != 508 + 9 * 2032]),
    "real-parts-also-repeated": pad(np.repeat(noise(40_000, 0.01), 2))[:65536],
    "too-few-blocks": pad(noise(4096, 0.01))[:6000],
    "clipped": pad(clipped_tone(8, 40_000))[:65536],
    # under 30 % of the buffer, but regular: an ordinary stream before or after
    "blocks-at-the-start-only": np.concatenate([pad(noise(40_000, 0.01))[:12_192], noise(53_344, 0.01, 2)]),
    "blocks-at-the-end-only": np.concatenate([noise(53_344, 0.01, 2), pad(noise(40_000, 0.01))[:12_192]]),
}


@pytest.mark.parametrize("stream", ONLY_PARTLY.values(), ids=ONLY_PARTLY)
def test_what_only_partly_looks_like_held_blocks_is_suspect_and_untouched(stream):
    keep, factor, period, _ = held_blocks(stream)
    assert keep is None and (factor, period) == (1, 0)
    clean, factor, suspect, _ = undo_repeats(stream)
    assert (factor, suspect) == (1, True) and np.array_equal(clean, stream)


def gated_tone():
    """Regularly keyed at a quarter duty, with receiver noise in the gaps."""
    x = noise(65536, 0.001)
    on = np.arange(65536) % 2032 < 508
    x[on] += tone_in_noise(65536)[on]
    return x


@pytest.mark.parametrize("stream", [gated_tone(), noise(), np.full(65536, 0.1, np.complex64),
                                    np.zeros(65536, np.complex64), tone_in_noise(65536)],
                         ids=["gated-tone", "noise", "constant", "silence", "tone"])
def test_streams_without_held_runs_are_left_alone(stream):
    assert held_blocks(stream) == (None, 1, 0, False)
    clean, factor, suspect, _ = undo_repeats(stream)
    assert (factor, suspect) == (1, False) and np.array_equal(clean, stream)


def test_rate_check_script_reports_the_block_period_and_kept_share(monkeypatch, capsys):
    class Padded(FakeDevice):
        data, at = pad(noise(400_000, 0.01)), 0

        def readStream(self, stream, buffs, n, timeoutUs=0):
            buffs[0][:n] = self.data[self.at:self.at + n]
            self.at += n
            return types.SimpleNamespace(ret=n)

    fake_soapy(monkeypatch, Padded)
    path = Path(__file__).resolve().parents[1] / "scripts" / "sdr_rate_check.py"
    spec = importlib.util.spec_from_file_location("sdr_rate_check", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "RATES", (1e6,))
    script.main([])
    record = json.loads(capsys.readouterr().out.splitlines()[0])
    assert (record["factor"], record["held_block_period"], record["suspect"]) == (4, 2032, False)
    assert abs(record["kept_share"] - 0.25) < 0.01


# every start phase of a held block: the edges of the real part and of the held part, and a spread
PHASES = sorted({0, 1, 507, 508, 509, 571, 572, 2001, 2002, 2030, 2031, *range(3, 2032, 37)})


@pytest.mark.parametrize("averages", [4, 8, 64])
def test_small_measurements_of_held_blocks_are_corrected_at_every_start_phase(averages, monkeypatch):
    n = 1024 * averages
    inner, sizes = FixedIq(), []
    monkeypatch.setattr(spectrum, "power_spectrum", lambda iq, fft: sizes.append(len(iq)) or power_spectrum(iq, fft))
    band = {"name": "ism", "center_hz": 915e6, "sample_rate": 2e6}
    for cut in PHASES if averages < 64 else PHASES[::5]:
        adapter = SpectrumAdapter("sdr", "n", {"period_s": 60, "averages": averages, "bands": [band]},
                                  source=HeldIq(inner, cut))
        for i in range(2):  # the first finds the pattern, the second reads with what was learned
            events = adapter.poll(T0 + timedelta(seconds=60 * i))
            assert all("rate_corrected" in e.quality["flags"] for e in events), cut
    assert set(sizes) == {n}  # never fewer samples than were asked for


@pytest.mark.parametrize("averages", [4, 8])
def test_a_recording_of_one_small_measurement_still_works(tmp_path, averages):
    path = tmp_path / "one.cf32"
    noise(1024 * averages, 0.01).tofile(path)
    adapter = SpectrumAdapter("sdr", "n", {"source": "file", "path": str(path), "averages": averages})
    assert all(e.quality == {"score": 1.0, "flags": ["uncalibrated"]} for e in adapter.poll(T0))


def test_a_few_long_constant_runs_in_an_ordinary_stream_are_no_reason_for_suspicion():
    stream = gaps(noise(65536, 0.01), [(s, 100) for s in range(1000, 60_000, 9000)])  # 1 % of the samples
    assert held_blocks(stream) == (None, 1, 0, False) and undo_repeats(stream)[1:3] == (1, False)


def test_real_samples_equal_to_the_held_value_are_not_lost():
    x = noise(100_000, 0.01)
    x[506::5080] = x[507::5080]  # the sample before the held one has the same value
    x[1524::5080] = x[1523::5080]  # and here the first one of the next block
    x[2031::5080] = x[2030::5080]
    for cut in (0, 64, 572, 1525, 2002):
        stream = pad(x, cut)[:65536]
        clean, factor, suspect, _ = undo_repeats(stream)
        first = min(cut, 507)
        assert (factor, suspect) == (4, False)
        assert np.array_equal(clean, x[first:first + len(clean)]), cut


def test_rate_check_script_gives_no_phase_without_a_factor():
    path = Path(__file__).resolve().parents[1] / "scripts" / "sdr_rate_check.py"
    spec = importlib.util.spec_from_file_location("sdr_rate_check", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    counts = np.full(8000, 4)
    counts[100::400] = 2000  # multiples of 4, so 4-fold on the face of it, but with irregular long runs
    record = script.describe(np.repeat(noise(8000, 0.01), counts)[1:])
    assert (record["factor"], record["phase"], record["suspect"]) == (1, 0, True)


@pytest.mark.parametrize("cut", [1, 2])
@pytest.mark.parametrize("equal", [2, 3, 4])
def test_equal_real_samples_at_the_start_of_the_buffer_cost_nothing(cut, equal):
    x = noise(100_000, 0.01)
    x[cut:cut + equal] = x[cut]  # looks like the rest of a held run that is too short to count
    clean, factor, suspect, _ = undo_repeats(pad(x, cut)[:65536])
    assert (factor, suspect) == (4, False)
    assert np.array_equal(clean, x[cut:cut + len(clean)]) and len(clean) > 16_000


@pytest.mark.parametrize("averages, spare", [(4, 0), (4, 100), (8, 0), (64, 0), (64, 100)])
@pytest.mark.parametrize("cut", [0, 572, 2002])
def test_a_recording_of_just_n_times_factor_held_samples_is_still_corrected(tmp_path, averages, spare, cut):
    n = 1024 * averages
    path = tmp_path / "held.cf32"
    pad(tone_in_noise(), cut)[:n * 4 + spare].tofile(path)  # short of one block more than n * factor
    adapter = SpectrumAdapter("sdr", "n", {"source": "file", "path": str(path), "averages": averages,
                                           "period_s": 60})
    for i in range(2):
        events = adapter.poll(T0 + timedelta(seconds=60 * i))
        assert all(e.quality["flags"] == ["uncalibrated", "rate_corrected"] for e in events)


def test_held_blocks_are_logged_as_such(caplog, logged):
    with caplog.at_level(logging.WARNING, logger="signalweave.sdr"):
        poll(HeldIq(FixedIq()))
    assert len(logged("signalweave.sdr")) == 2
    assert all("held" in r.getMessage() and "2032" in r.getMessage() for r in logged("signalweave.sdr"))


def quiet(sigma, n=65536, seed=0, dc=0.0):
    """Noise of `sigma` converter steps, quantised: the values are few, so neighbours are often equal by chance."""
    return (np.round(noise(n, sigma, seed) + dc * (1 + 1j)) / 2048).astype(np.complex64)


@pytest.mark.parametrize("sigma, dc", [(0.2, 0.0), (0.22, 0.0), (0.3, 0.0), (0.2, 0.3)])
@pytest.mark.parametrize("length", [65536, 262144])
def test_very_quiet_input_is_not_called_suspect(sigma, dc, length):
    for seed in range(5):
        stream = quiet(sigma, length, seed, dc)
        clean, factor, suspect, period = undo_repeats(stream)
        assert (factor, suspect, period) == (1, False, 0) and np.array_equal(clean, stream), seed


def test_the_quiet_cases_really_look_like_repeats():
    q = quiet(0.2)
    same = q[1:] == q[:-1]
    changes = np.flatnonzero(~same) + 1
    assert same.mean() > 0.9 and np.diff(changes).max() >= spectrum.MIN_HELD


def test_very_quiet_input_is_measured_without_a_flag():
    adapter, events = poll(FixedIq(lambda rate: quiet(0.2, 300_000)))
    assert events and all(e.quality == {"score": 1.0, "flags": ["uncalibrated"]} for e in events)
    assert "repeat_factor" not in adapter.health.resource


@pytest.mark.parametrize("sigma", [0.3, 0.45])
def test_quiet_repeated_or_padded_input_is_still_seen(sigma):
    x = quiet(sigma, 100_000)
    assert undo_repeats(np.repeat(x, 4)[:65536])[1:3] == (4, False)
    assert undo_repeats(np.delete(np.repeat(x, 2), 32_769)[:65536])[1:3] == (1, True)  # a lost sample
    assert undo_repeats(pad(x)[:262144])[1:3] != (1, False)  # corrected or reported, never passed as clean


def test_quiet_input_that_is_correlated_stays_suspect():
    # half of the samples copy their neighbour, at random: more repeats than the values' frequencies explain
    x = quiet(0.3)
    copy = np.flatnonzero(np.random.default_rng(5).random(len(x)) < 0.5)
    for i in copy[copy > 0]:
        x[i] = x[i - 1]
    assert undo_repeats(x)[1:3] == (1, True)


class FailingBand(FixedIq):
    """Fails on the band at `bad` Hz while `failing`."""

    def __init__(self, bad):
        super().__init__()
        self.bad, self.failing = bad, True

    def read(self, center_hz, sample_rate, n):
        if self.failing and center_hz == self.bad:
            raise OSError("SDR read failed (-2)")
        return super().read(center_hz, sample_rate, n)


def test_a_failed_band_does_not_drop_the_bands_measured_before_it():
    source = FailingBand(433.92e6)  # the second of the two default bands
    adapter = SpectrumAdapter("sdr", "n", {"period_s": 60}, source=source)
    with pytest.raises(OSError) as caught:
        adapter.poll(T0)
    events = caught.value.partial_events
    assert [(e.event_type, e.metadata["band"]) for e in events] == [("rf.band_power", "wifi_2g4"),
                                                                    ("rf.spectrum", "wifi_2g4")]
    assert adapter.health.events_emitted == 2 and not adapter.ready
    assert adapter.poll(T0 + timedelta(seconds=59)) == []  # not repeated at every tick
    source.failing, adapter._source = False, source
    assert len(adapter.poll(T0 + timedelta(seconds=60))) == 4 and adapter.ready


def test_a_failure_in_the_first_band_carries_nothing_and_is_tried_again_at_once():
    source = FailingBand(2.437e9)
    adapter = SpectrumAdapter("sdr", "n", {"period_s": 60}, source=source)
    with pytest.raises(OSError) as caught:
        adapter.poll(T0)
    assert not hasattr(caught.value, "partial_events") and not adapter.ready
    source.failing, adapter._source = False, source
    assert len(adapter.poll(T0 + timedelta(seconds=1))) == 4
