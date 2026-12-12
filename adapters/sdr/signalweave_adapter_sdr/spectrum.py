"""Receive-only aggregate spectrum measurements.

IQ samples live only inside `poll`: what leaves is band power, noise floor, occupancy and a coarse
spectrum (too coarse and too slow to carry content). Nothing is demodulated, and no source has a
transmit path. The SoapySDR source is hardware-untested.

Levels are dB relative to the ADC full scale unless `calibration_db` is configured, in which case
that offset is added; without it events carry the `uncalibrated` quality flag.

config: source ("soapy" | "file" | "synthetic"), bands ([{name, center_hz, sample_rate}]),
period_s, fft_size, averages, spectrum_bins (0 disables), occupancy_threshold_db,
calibration_db, driver (soapy args, e.g. "driver=bladerf"), gain_db, path (cf32 file).
"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

import numpy as np
from signalweave_events import make_event
from signalweave_events.privacy import LABEL
from signalweave_sdk import Capabilities, SensorAdapter, seconds_since

DEFAULT_BANDS = [{"name": "wifi_2g4", "center_hz": 2.437e9, "sample_rate": 20e6},
                 {"name": "ism_433", "center_hz": 433.92e6, "sample_rate": 2e6}]


class IqSource(Protocol):
    def read(self, center_hz: float, sample_rate: float, n: int) -> tuple[np.ndarray, bool]:
        """(n complex64 samples in [-1, 1], overflowed)."""

    def close(self) -> None: ...


class SyntheticIq:
    """Noise plus optional tones, for tests: tones = [(offset_hz, amplitude)]."""

    def __init__(self, tones=(), noise: float = 0.001, seed: int = 0):
        self.tones, self.noise, self.rng = list(tones), noise, np.random.default_rng(seed)

    def read(self, center_hz, sample_rate, n):
        t = np.arange(n) / sample_rate
        x = self.noise * (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)) / np.sqrt(2)
        for offset, amp in self.tones:
            x = x + amp * np.exp(2j * np.pi * offset * t)
        return x.astype(np.complex64), False

    def close(self):
        pass


class FileIq:
    """Replays a cf32 recording (loops). For development with your own authorised captures."""

    def __init__(self, path: str):
        self._data = np.memmap(path, np.complex64, "r")
        self._pos = 0

    def read(self, center_hz, sample_rate, n):
        if len(self._data) < n:
            raise ValueError("IQ file is shorter than one measurement")
        if self._pos + n > len(self._data):
            self._pos = 0
        out = np.array(self._data[self._pos:self._pos + n])
        self._pos += n
        return out, False

    def close(self):
        pass


class SoapyIq:
    """RX through SoapySDR (system package). Only RX stream calls are ever made."""

    def __init__(self, args: str = "driver=bladerf", gain_db: float | None = None):
        import SoapySDR

        self._s = SoapySDR
        self._dev = SoapySDR.Device(args)
        if gain_db is not None:
            self._dev.setGain(SoapySDR.SOAPY_SDR_RX, 0, float(gain_db))
        self._stream = self._dev.setupStream(SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_CF32)

    def read(self, center_hz, sample_rate, n):
        rx = self._s.SOAPY_SDR_RX
        self._dev.setSampleRate(rx, 0, float(sample_rate))
        self._dev.setFrequency(rx, 0, float(center_hz))
        self._dev.activateStream(self._stream)
        try:
            out = np.empty(n, np.complex64)
            chunk = np.empty(65536, np.complex64)
            discard, got, overflow = 8192, 0, False  # settle after retuning
            for _ in range(4 * (n + discard) // 1024 + 100):  # bounded: never hang the supervisor
                r = self._dev.readStream(self._stream, [chunk], len(chunk), timeoutUs=200_000)
                if r.ret == self._s.SOAPY_SDR_OVERFLOW:
                    overflow = True
                    continue
                if r.ret < 0:
                    raise OSError(f"SDR read failed ({r.ret})")
                data = chunk[: r.ret]
                skip = min(discard, len(data))
                discard, data = discard - skip, data[skip:]
                take = min(len(data), n - got)
                out[got:got + take] = data[:take]
                got += take
                if got == n:
                    return out, overflow
            raise TimeoutError("SDR delivered too few samples")
        finally:
            self._dev.deactivateStream(self._stream)

    def close(self):
        self._dev.closeStream(self._stream)


def power_spectrum(iq: np.ndarray, fft_size: int) -> np.ndarray:
    """Averaged Hann-windowed periodogram, linear power per bin, DC-centred. A full-scale tone's
    bins sum to 1.0 (0 dBFS)."""
    frames = iq[: len(iq) // fft_size * fft_size].reshape(-1, fft_size)
    window = np.hanning(fft_size).astype(np.float32)
    spec = np.fft.fftshift(np.fft.fft(frames * window, axis=1), axes=1)
    return (np.abs(spec) ** 2).mean(axis=0) / (fft_size * (window**2).sum())


def db(x) -> np.ndarray:
    return 10 * np.log10(np.maximum(x, 1e-20))


def measure(psd: np.ndarray, threshold_db: float) -> tuple[float, float, float]:
    """(band power dB, noise floor dB per band, occupancy 0..1)."""
    mid = len(psd) // 2
    clean = psd.copy()
    clean[mid - 1:mid + 2] = np.median(psd)  # direct-conversion receivers have a DC spike
    # 20th percentile: robust while less than ~80 % of the band is busy
    floor_bin = np.percentile(clean, 20)
    occupancy = float((db(clean) > db(floor_bin) + threshold_db).mean())
    return float(db(clean.sum())), float(db(floor_bin * len(psd))), occupancy


class SpectrumAdapter(SensorAdapter):
    adapter_name = "spectrum"

    def __init__(self, *a, source: IqSource | None = None, **kw):
        super().__init__(*a, **kw)
        self._source = source
        self.synthetic = self.config.get("source") == "synthetic"
        self._last: datetime | None = None
        self.bands = self.config.get("bands", DEFAULT_BANDS)
        for band in self.bands:
            if not LABEL.fullmatch(str(band["name"])):
                raise ValueError(f"band name {band['name']!r}: lower-case letters, digits, _ and - only")

    def capabilities(self) -> Capabilities:
        return Capabilities(("rf.band_power", "rf.spectrum"), timestamp_precision_ms=1000.0,
                            requires_hardware=True, notes="receive-only, aggregate only")

    def _open(self) -> IqSource:
        kind = self.config.get("source", "soapy")
        if kind == "synthetic":
            return SyntheticIq(tones=[(250e3, 0.05)], seed=int(self.config.get("seed", 0)))
        if kind == "file":
            return FileIq(self.config["path"])
        if kind == "soapy":
            return SoapyIq(self.config.get("driver", "driver=bladerf"), self.config.get("gain_db"))
        raise ValueError(f"unknown IQ source {kind!r}")

    def stop(self) -> None:
        self._close()
        super().stop()

    def _close(self) -> None:
        if self._source:
            self._source.close()
        self._source = None

    def poll(self, now: datetime):
        if seconds_since(now, self._last) < float(self.config.get("period_s", 60)):
            return []
        if self._source is None:
            self._source = self._open()
        fft = int(self.config.get("fft_size", 1024))
        n = fft * int(self.config.get("averages", 64))
        bins = int(self.config.get("spectrum_bins", 128))
        offset = self.config.get("calibration_db")
        events = []
        for band in self.bands:
            try:
                iq, overflow = self._source.read(band["center_hz"], band["sample_rate"], n)
            except Exception:
                self._close()  # reopen next time (device unplugged and replugged)
                raise
            psd = power_spectrum(iq, fft)
            power, floor, occupancy = measure(psd, float(self.config.get("occupancy_threshold_db", 6)))
            flags = ([] if offset is not None else ["uncalibrated"]) + (["overflow"] if overflow else [])
            common = dict(sensor_id=self.sensor_id, node_id=self.node_id, when=now,
                          adapter=self.adapter_name, adapter_version=self.adapter_version,
                          synthetic=self.synthetic, quality_flags=flags,
                          quality_score=0.5 if overflow else 1.0, stage="aggregate",
                          privacy_class="public", timestamp_uncertainty_ms=1000.0)
            shift = offset or 0.0
            events.append(make_event(event_type="rf.band_power", metadata={
                "band": band["name"], "center_hz": band["center_hz"], "bandwidth_hz": band["sample_rate"],
                "power_dbm": round(power + shift, 2), "noise_floor_dbm": round(floor + shift, 2),
                "occupancy": round(occupancy, 3)}, **common))
            if bins:
                grouped = psd[: len(psd) // bins * bins].reshape(bins, -1).sum(axis=1)
                events.append(make_event(event_type="rf.spectrum", retention_category="short", metadata={
                    "band": band["name"], "center_hz": band["center_hz"], "span_hz": band["sample_rate"],
                    "bins_dbm": [round(float(v) + shift, 1) for v in db(grouped)]}, **common))
        self._last = now
        self.health.events_emitted += len(events)
        return events
