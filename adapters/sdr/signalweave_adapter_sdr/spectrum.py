"""Receive-only aggregate spectrum measurements.

IQ samples live only as long as one measurement: what leaves is band power, noise floor, occupancy and a coarse
spectrum (too coarse and too slow to carry content). Nothing is demodulated, and no source has a
transmit path. The SoapySDR source is experimental: tried only briefly, on one bladeRF 2.0 micro.

Levels are dB relative to the ADC full scale unless `calibration_db` is configured, in which case
that offset is added; without it events carry the `uncalibrated` quality flag.

Some receive chains can deliver every sample several times in a row (seen as a delivered rate four
times the requested one on a bladeRF 2.0 micro; the cause and the exact structure are not known).
Left alone this squeezes the band into the middle of the spectrum and spoils floor and occupancy.
Each measurement is therefore checked: a clean k-fold repetition is undone by keeping one sample in
k (flag `rate_corrected`), and many repeats without a clean structure are only reported (flag
`rate_suspect`). Very quiet input, quantised to a few levels, also repeats; repeats that are what its own
level frequencies predict for independent samples are left alone. That has a margin, so some real repetition in
such input passes unflagged: on synthetic noise of 0.2 to 0.3 converter steps, 5% of the samples duplicated or
overwritten at random was never reported, and 10 to 20% often was not. Wrong rates that do not repeat samples are
not detected.

A band that cannot be read ends its round: `poll` raises its error, carrying the events of the bands
already measured in `partial_events`. The adapter is not `ready` (no "ok" heartbeat, no "recovered") until a
measurement has been handed out, and again after such a round until a whole one succeeds.

`poll` never waits for a radio: a source that can block (`blocking = True`, which SoapySDR is) is
opened, read and evaluated on a worker thread, one measurement at a time. `poll` starts it and a later
`poll` hands out its events (stamped with the time it was started) or raises its error. A driver call
that does not return cannot be interrupted: `poll` then raises until it does, and no second
measurement is started beside it. Synthetic and file sources cannot stall and are measured inside `poll`.

A second form, seen on that radio through SoapySDR: short blocks of real samples, each followed
by its last value held for three times as long (`held_blocks`). The held copies are removed in the
same way and under the same flags.

config: source ("soapy" | "file" | "synthetic"), bands ([{name, center_hz, sample_rate}]),
period_s, fft_size, averages, spectrum_bins (0 disables), occupancy_threshold_db,
calibration_db, driver (soapy args, e.g. "driver=bladerf"), driver_root (full path of a SoapySDR installation
of your own, whose driver modules are used instead of the system's), gain_db, path (cf32 file), mobile (a table with any
of bands, period_s and gain_db, used while the node moves; ADR-0046), sweep (a table with bands, and optionally
period_s and for_s, and needs gain_db, as then does the adapter: for that long after the start, `rf.sweep` levels
of these bands are sent, between rounds of the usual ones, ADR-0047).
"""
from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
import weakref
from datetime import datetime, timedelta
from typing import Protocol

import numpy as np
from signalweave_events import make_event
from signalweave_events.privacy import LABEL
from signalweave_events.regions import sweep_bands
from signalweave_sdk import Capabilities, Reason, SensorAdapter, fingerprint, seconds_since

log = logging.getLogger("signalweave.sdr")

DEFAULT_BANDS = [{"name": "wifi_2g4", "center_hz": 2.437e9, "sample_rate": 20e6},
                 {"name": "ism_433", "center_hz": 433.92e6, "sample_rate": 2e6}]
SWEEP_MAX_S = 7200
STUCK_S = 30.0  # beyond a read's own deadline: then the driver is taken to be stuck
STOP_WAIT_S = 2.0  # how long `stop` waits for a measurement to be abandoned
# what a driver may say about which radio it is, besides the numbers that are known: what is given as `serial=`, the
# first word with a digit after "serial" (and "number", "is", ...), and long or shortened hexadecimal numbers
SERIAL = re.compile(r"(?i)(serial(?:\(\))?\s?=\s?|serial(?:[\W_]|number|num|nr|no|is|was)*(?=[\w.-]*\d))"
                    r"[\w.-]+"
                    r"|\b(?:0x)?[0-9a-f]{12,}\b"
                    r"|\b[0-9a-f]{4,}\.\.+[0-9a-f]{4,}\b"
                    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4,}){3,}\b")
NUMBERED = re.compile(r"\b(?=\w*\d)\w{6,}\b")  # in a message about serials, any longer word with a digit can be one
_known: set[str] = set()  # the serial numbers of the radios used, in memory only, to take them out of messages
_quieted: object = None  # the SoapySDR module whose log goes through `quiet_soapy`
_quieting = threading.Lock()
_asking = threading.Event()  # set while a radio is asked for its serial number: nothing knows it yet


def read_deadline(n: int, sample_rate: float) -> float:
    """Seconds a source may take for n samples."""
    return max(2.0, 4 * n / sample_rate + 1.0)


def _remember_serial(serial) -> None:
    serial = str(serial or "").strip()
    if len(serial) >= 4:  # shorter ones would tear up ordinary numbers
        _known.add(serial)
        if len(serial) >= 16:  # also shown shortened
            _known.update((serial[:8], serial[-8:]))


def without_serials(text: str) -> str:
    for serial in sorted(_known, key=len, reverse=True):
        text = re.sub(re.escape(serial), "[removed]", text, flags=re.IGNORECASE)
    about = "serial" in text.lower()
    text = SERIAL.sub(lambda m: (m[1] or "") + "[removed]", text)
    return NUMBERED.sub("[removed]", text) if about else text


def _to_raise_later(exc: Exception) -> Exception:
    """Without its traceback, which would keep the samples alive, and without serial numbers: it will be logged."""
    exc.__context__ = None
    exc.args = tuple(type(a)(without_serials(a)) if isinstance(a, str) else a for a in exc.args)
    return exc.with_traceback(None)


def quiet_soapy():
    """SoapySDR, with its log set up before any driver is loaded or asked for radios. At its normal level a driver
    writes the radio's serial number to the log each time it is opened. Warnings and errors go to our log,
    without one."""
    global _quieted
    import SoapySDR

    def driver_says(level, message):
        try:  # an exception must not travel back into the driver
            if level <= SoapySDR.SOAPY_SDR_WARNING:  # overflow marks come at any level
                said = "(a message left out: it came while the serial number was read)" if _asking.is_set() else (
                    without_serials(" ".join(str(message).split()))[:300])
                log.log(logging.ERROR if level <= SoapySDR.SOAPY_SDR_ERROR else logging.WARNING,
                        "radio driver: %s", said)
        except Exception:  # noqa: BLE001
            pass

    with _quieting:
        SoapySDR.setLogLevel(SoapySDR.SOAPY_SDR_WARNING)  # wins over SOAPY_SDR_LOG_LEVEL
        # once only: replacing a handler makes SoapySDR 0.8.1 fall back to its own, which prints messages as they are
        if _quieted is not SoapySDR:
            SoapySDR.registerLogHandler(driver_says)
            _quieted = SoapySDR
    return SoapySDR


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
            raise ValueError(Reason("IQ file is shorter than one measurement"))
        if self._pos + n > len(self._data):
            self._pos = 0
        out = np.array(self._data[self._pos:self._pos + n])
        self._pos += n
        return out, False

    def close(self):
        pass


class SoapyIq:
    """RX through SoapySDR (system package). Only RX stream calls are ever made.

    Every read sets rate and frequency, sets up a stream and closes it again before returning, so the radio
    does not stream between measurements and is never reconfigured while a stream exists. SoapyBladeRF
    keeps a stream running through `deactivateStream`; on a bladeRF 2.0 micro, reads stalled when it was
    retuned like that and did not once the stream was closed first (research/HARDWARE-BENCHMARKS.md).
    """

    blocking = True

    def __init__(self, args: str = "driver=bladerf", gain_db: float | None = None, root: str | None = None):
        if root:
            if not os.path.isdir(root):
                raise FileNotFoundError(Reason("the directory given as driver_root is not there"))
            os.environ["SOAPY_SDR_ROOT"] = root  # read when the first driver is loaded
        SoapySDR = quiet_soapy()

        self.cancelled = threading.Event()  # set: give up the read in progress
        self._s = SoapySDR
        if given := re.search(r"serial=([^,]+)", args):
            _remember_serial(given[1])
        try:
            self._dev = SoapySDR.Device(args)
        except RuntimeError:  # its own text can repeat the arguments
            raise RuntimeError(Reason("the radio cannot be opened: it is not connected, its driver is missing or "
                                      "another program uses it")) from None
        _asking.set()
        try:
            _remember_serial(self._dev.getHardwareInfo()["serial"])
        except Exception:  # noqa: BLE001 - not every radio has one; the patterns still apply
            pass
        finally:
            _asking.clear()
        if gain_db is not None:
            self._dev.setGainMode(SoapySDR.SOAPY_SDR_RX, 0, False)  # no automatic gain
            self._dev.setGain(SoapySDR.SOAPY_SDR_RX, 0, float(gain_db))

    def read(self, center_hz, sample_rate, n):
        rx = self._s.SOAPY_SDR_RX
        self._dev.setSampleRate(rx, 0, float(sample_rate))
        self._dev.setFrequency(rx, 0, float(center_hz))
        stream = self._dev.setupStream(rx, self._s.SOAPY_SDR_CF32)
        deadline = time.monotonic() + read_deadline(n, sample_rate)  # never hang the measurement
        nothing_yet = getattr(self._s, "SOAPY_SDR_TIMEOUT", -1)
        failed = True
        try:
            self._dev.activateStream(stream)
            out = np.empty(n, np.complex64)
            chunk = np.empty(65536, np.complex64)
            discard, got, overflow = 8192, 0, False  # settle after retuning
            while time.monotonic() < deadline:
                if self.cancelled.is_set():
                    raise OSError(Reason("SDR read cancelled"))
                r = self._dev.readStream(stream, [chunk], len(chunk), timeoutUs=200_000)
                if r.ret == self._s.SOAPY_SDR_OVERFLOW:
                    overflow = True
                    continue
                if r.ret == nothing_yet:
                    continue
                if r.ret < 0:
                    raise OSError(Reason(f"SDR read failed ({r.ret})"))
                data = chunk[: r.ret]
                skip = min(discard, len(data))
                discard, data = discard - skip, data[skip:]
                take = min(len(data), n - got)
                out[got:got + take] = data[:take]
                got += take
                if got == n:
                    failed = False
                    return out, overflow
            raise TimeoutError(Reason(f"SDR delivered too few samples ({got} of {n}, overflow={overflow})"))
        finally:
            self._end_stream(stream, failed)

    def _end_stream(self, stream, failed: bool) -> None:
        """Deactivate and close. Only a stream that cannot be closed after a good read raises."""
        try:
            self._dev.deactivateStream(stream)
        except Exception as exc:  # noqa: BLE001 - closing is what ends the stream
            log.warning("deactivating the SDR stream failed: %s", type(exc).__name__)
        try:
            self._dev.closeStream(stream)  # deactivating alone leaves SoapyBladeRF streaming
        except Exception as exc:
            if not failed:
                raise  # the stream may still run: the radio has to be reopened before it is tuned again
            log.warning("closing the SDR stream failed: %s", type(exc).__name__)  # the read's error matters more

    def close(self):
        pass  # no stream outlives the read that set it up


def _clipped(iq: np.ndarray) -> bool:
    return bool(((np.abs(iq.real) >= 0.99) | (np.abs(iq.imag) >= 0.99)).mean() > 0.05)


def _by_chance(iq: np.ndarray) -> bool:
    """Are the runs of equal samples what independent draws from the buffer's own values would give?

    Input only a few steps of the converter strong takes few values, so neighbours are often equal and, by
    chance, long runs occur. A repeated or padded stream has far fewer or far longer runs than its values'
    frequencies predict. Correlated quiet input has longer ones too, and stays suspect. The margin of 20% also
    lets a moderate share of randomly duplicated samples through in very quiet input (see the module docstring).
    """
    n = len(iq)
    share_of = np.unique(iq, return_counts=True)[1] / n
    starts = np.concatenate(([0], np.flatnonzero(iq[1:] != iq[:-1]) + 1))
    lengths = np.diff(np.append(starts, n))
    t = 1
    while t <= 2 * lengths.max():
        expected = n * float(np.sum((1 - share_of) * share_of**t))  # runs of at least t samples
        seen = int(np.count_nonzero(lengths >= t))
        if abs(seen - expected) > 0.2 * expected + 5 * math.sqrt(expected) + 2:
            return False
        t *= 2
    return True


def repeat_structure(iq: np.ndarray) -> tuple[int, int, bool]:
    """(factor, phase, suspect): does each sample arrive `factor` times in a row?

    `phase` is the index of the first complete group, so `iq[phase::factor]` is the stream without the
    repeats. `suspect` means repeats that cannot safely be undone: no clean structure, or a clipped
    input, whose flat tops look like repeats. A constant stream below full scale gives (1, 0, False):
    there is no telling. So do repeats that are no more than chance (`_by_chance`).
    """
    if len(iq) < 2:
        return 1, 0, False
    same = iq[1:] == iq[:-1]
    share = float(same.mean())
    if _clipped(iq):  # clipped: a tone can then look exactly like a repeated stream, so touch nothing
        return 1, 0, share >= 0.25
    if share < 0.25 or share > 0.995:  # an ordinary stream, or a flat one
        return 1, 0, False
    changes = np.flatnonzero(~same) + 1
    # groups that happen to be equal only make a distance a multiple of k, so the gcd still finds k.
    # All of the buffer is used, so that a slip anywhere in it is seen.
    runs = np.diff(changes)
    k = int(np.gcd.reduce(runs))  # 0 if there are fewer than two changes
    common = int(np.bincount(runs).argmax()) if len(runs) else 0  # the most frequent run length
    if 2 <= k <= 16 and common == k:
        return k, int(changes[0]) % k, False
    # a k-fold stream that lost samples can leave a smaller common divisor: half undone is not undone.
    # Otherwise many repeats, or a usual run longer than one sample, are suspicious - unless it is chance.
    suspect = 2 <= k <= 16 or share >= 0.6 or common >= 2
    return 1, 0, suspect and not _by_chance(iq)


MIN_HELD = 64  # samples: in a received signal a run this long occurs only by chance in very quiet input
MIN_HELD_RUNS = 4  # complete ones, before a pattern is believed
HELD_SLACK = 4  # samples: a real sample equal to its neighbour by chance moves a run's edge
MIN_HELD_SHARE = 0.3  # of the buffer in long runs before they say anything; a 2-fold hold is about half
MIN_DETECT = 16384  # samples read at least, so that there are whole blocks to see (8 of the ones measured)


def held_blocks(iq: np.ndarray) -> tuple[np.ndarray | None, int, int, bool]:
    """(keep mask, factor, period, suspect): are blocks of samples padded by holding their last value?

    The pattern: every `period` samples, `period / factor` real ones, the last of which is then repeated
    until the period ends. It is only accepted whole: several long runs of near-equal length at a
    regular spacing over the entire buffer (the first and last may be cut off), a held share of
    (factor - 1) / factor for a factor of 2 to 16, held values that are not one idle level, and an
    ordinary stream once the copies are gone. `iq[mask]` then drops all but the first of each run.
    Long runs that do not fit all of this give `suspect` and no mask, unless they are no more than chance
    (`_by_chance`). Clipped and flat input is left to `repeat_structure`.

    A real sample equal to the held value lengthens a run. Where the lengths are exactly those of the
    factor, the copies are dropped on the grid the runs share, so that sample is kept; with other
    lengths (all within the allowed slack) up to a few such samples at the edges of a run are lost.

    What this cannot tell apart: a signal keyed regularly so that it freezes at its own last value
    for exactly (factor - 1) / factor of each period looks the same, and would be shortened.
    """
    nothing = (None, 1, 0, False)

    def partly():
        return nothing if _by_chance(iq) else (None, 1, 0, True)

    if len(iq) < 2 or _clipped(iq):
        return nothing
    same = iq[1:] == iq[:-1]
    if same.mean() > 0.995:  # flat
        return nothing
    starts = np.concatenate(([0], np.flatnonzero(~same) + 1))
    lengths = np.diff(np.append(starts, len(iq)))
    held = lengths >= MIN_HELD
    s, length_of = starts[held], lengths[held]
    # long runs that cover little of the buffer say something only if they are regular held blocks
    small = length_of.sum() < MIN_HELD_SHARE * len(iq)

    def odd():
        return nothing if small else partly()

    e = s + length_of
    whole = (s > 0) & (e < len(iq))  # not cut off by either end of the buffer
    if whole.sum() < MIN_HELD_RUNS:
        return odd()
    length = int(np.median(length_of[whole]))
    period = int(np.median(np.diff(s[whole])))
    real = period - (length - 1)  # the first of a held run is the last real sample
    factor = round(period / real) if real > 0 else 0
    if not 2 <= factor <= 16 or abs(real - period / factor) > HELD_SLACK:
        return odd()
    if (np.abs(length_of[whole] - length).max() > HELD_SLACK or length_of.max() > length + HELD_SLACK
            # a run cut off at the start still ends on the grid, one cut off at the end still starts on it
            or np.any(np.abs(np.diff(e[e < len(iq)]) - period) > HELD_SLACK)
            or np.any(np.abs(np.diff(s[s > 0]) - period) > HELD_SLACK)):
        return odd()
    if small:  # held blocks in part of the buffer only
        return partly()
    if np.unique(iq[s[whole]], return_counts=True)[1].max() > whole.sum() / 2:
        return partly()  # gaps at one level (zeros, say) are not "the last sample, held"
    runs = list(zip(s.tolist(), e.tolist(), strict=True))
    # before the first and after the last: real samples, and at most a piece of a run too short to count
    if lengths[0] > 1 and abs(s[0] - lengths[0] - (real - 1)) <= HELD_SLACK:
        runs.append((0, int(lengths[0])))
    elif s[0] > real - 1 + HELD_SLACK:
        return partly()
    if lengths[-1] > 1 and abs(starts[-1] - e[-1] - (real - 1)) <= HELD_SLACK:
        runs.append((int(starts[-1]), len(iq)))
    elif len(iq) - e[-1] > real + HELD_SLACK:
        return partly()
    keep = np.ones(len(iq), bool)
    copies = period - period // factor  # held copies per block, if the block divides exactly
    exact = period % factor == 0 and length - 1 == copies
    grid = int(np.median(s[whole] - np.rint((s[whole] - s[whole][0]) / period) * period))
    for start, end in runs:
        first, stop = start, end
        if exact:  # where the grid puts the last real sample of this block; a run may reach further
            anchor = start if end == len(iq) else end - length
            at = grid + round((anchor - grid) / period) * period
            low = max(at, 0)
            high = max(low, min(at + copies + 1, len(iq)))  # never negative: it would slice from the end
            if start <= low and high <= end:  # not so after a slip: then the run speaks for itself
                first, stop = low, high
        keep[first + 1:stop] = False
    # whatever the above did: `real` samples per block must be left, or the data is not touched
    blocks = len(iq) // period
    if not blocks * (real - HELD_SLACK) <= keep.sum() <= (blocks + 1) * (real + HELD_SLACK):
        return partly()
    left, _, left_suspect = repeat_structure(iq[keep])
    if left > 1 or left_suspect:
        return partly()
    return keep, factor, period, False


def undo_repeats(iq: np.ndarray) -> tuple[np.ndarray, int, bool, int]:
    """(samples without repeats, factor, suspect, held block period or 0). Suspect: `iq` unchanged."""
    keep, factor, period, suspect = held_blocks(iq)
    if keep is not None:
        return iq[keep], factor, False, period
    if suspect:
        return iq, 1, True, 0
    factor, phase, suspect = repeat_structure(iq)
    return iq[phase::factor], factor, suspect, 0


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


class _Job:
    """One measurement on a worker thread."""

    def __init__(self, started: datetime):
        self.started = started
        self.cancel = threading.Event()
        self.done = False
        self.due = time.monotonic() + STUCK_S  # opening; every read moves it
        self.result: tuple[list, int, Exception | None] | None = None
        self.error: Exception | None = RuntimeError("SDR measurement ended without a result")
        self.thread: threading.Thread


# A prepared-setting switch can replace the adapter while a cancelled driver call
# still owns the receiver. The worker keeps its thread alive until close completes.
_RETIRING: weakref.WeakValueDictionary[tuple[str, str], threading.Thread] = weakref.WeakValueDictionary()


class SpectrumAdapter(SensorAdapter):
    adapter_name = "spectrum"

    def __init__(self, *a, source: IqSource | None = None, **kw):
        super().__init__(*a, **kw)
        self._source = source
        self.synthetic = self.config.get("source") == "synthetic"
        self._last: datetime | None = None
        self._failing = False  # the last round failed before anything was measured
        self._measured = False  # a measurement has been handed out since the last `stop`
        self._job: _Job | None = None
        self._lock = threading.Lock()  # who closes the source: `stop` or the worker
        self._factors: dict[str, tuple[int, int]] = {}  # per band: last (repeat factor, held block period)
        self.bands = self.config.get("bands", DEFAULT_BANDS)
        mobile = self.config.get("mobile", {})
        if not isinstance(mobile, dict) or set(mobile) - {"bands", "period_s", "gain_db"}:
            raise ValueError("mobile takes a table with bands, period_s and gain_db only")
        self._mobile, self._moving = mobile, False
        self._switched = False  # measure at the next chance, with the other settings
        self._opened_gain: object = self.config.get("gain_db")  # of the open source
        if "bands" in mobile and not mobile["bands"]:
            raise ValueError("mobile.bands names no band")

        def number(value: object, above: float | None = None) -> bool:
            return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
                    and (above is None or value > above))

        sweep = self.config.get("sweep", {})
        if not isinstance(sweep, dict) or set(sweep) - {"bands", "region", "period_s", "gain_db", "for_s"}:
            raise ValueError("sweep takes a table with bands or region, period_s, gain_db and for_s only")
        if "region" in sweep:
            if "bands" in sweep:
                raise ValueError("sweep takes bands or region, not both")
            sweep = {**sweep, "bands": sweep_bands(sweep["region"])}
        if sweep and not sweep.get("bands"):
            raise ValueError("sweep.bands names no band")
        if ("period_s" in sweep and not number(sweep["period_s"], 0)
                or "gain_db" in sweep and not number(sweep["gain_db"])
                or "for_s" in sweep and not (number(sweep["for_s"], 0) and sweep["for_s"] <= SWEEP_MAX_S)
                or not all(number(b.get(k), 0) for b in sweep.get("bands", []) for k in ("center_hz", "sample_rate"))):
            raise ValueError("sweep: period_s, center_hz and sample_rate take a number above 0, gain_db a number, "
                             f"for_s at most {SWEEP_MAX_S}")
        # now, not on the road: these are first used when the node moves, with nobody there to read an error
        if ("period_s" in mobile and not number(mobile["period_s"], 0)
                or "gain_db" in mobile and not number(mobile["gain_db"])
                or not all(number(b.get(k), 0) for b in mobile.get("bands", []) for k in ("center_hz", "sample_rate"))):
            raise ValueError("mobile: period_s, center_hz and sample_rate take a number above 0, gain_db a number")
        self._sweep = sweep
        self._sweeping = False  # decided in `poll`, when no measurement is under way
        self._sweep_began: float | None = None  # on the monotonic clock: a corrected wall clock changes nothing
        self._home_last: datetime | None = None  # the last round of the usual bands, during a sweep and after it
        self._swept: datetime | None = None  # the last round of the sweep
        self._unread = 0  # bands the last round of the sweep could not read
        self._passes = 0  # of the sweep
        self._clock = time.monotonic
        if sweep and ("gain_db" not in sweep or self.config.get("gain_db") is None):
            # automatic gain turns a stronger signal into the same level: no meter. The usual bands need their own, or
            # the radio could stay at the sweep's gain
            raise ValueError("sweep needs gain_db in its table and for the usual bands")
        if "gain_db" in mobile and self.config.get("gain_db") is None:
            # not refused: a node that had this would not start after an update, and nothing of it would be watched
            log.warning("%s: mobile.gain_db is ignored: it needs a gain_db for the usual bands as well", self.sensor_id)
            self._mobile = {k: v for k, v in mobile.items() if k != "gain_db"}
        for band in [*self.bands, *mobile.get("bands", []), *sweep.get("bands", [])]:
            if not LABEL.fullmatch(str(band["name"])):
                raise ValueError(f"band name {band['name']!r}: lower-case letters, digits, _ and - only")
        root = self.config.get("driver_root")
        if root is not None and not (isinstance(root, str) and os.path.isabs(root)):
            raise ValueError("driver_root takes the full path of a directory")

    def _now_set(self, key: str, default=None, moving: bool | None = None):
        """A setting as it stands now: the one of `sweep` during a sweep, else the one of `mobile` while the node
        moves, else the adapter's own."""
        if self._sweeping and key in ("bands", "period_s", "gain_db"):
            return self._sweep.get(key, 1 if key == "period_s" else self.config.get(key, default))
        if (self._moving if moving is None else moving) and key in self._mobile:
            return self._mobile[key]
        return self.config.get(key, default)

    def settings_id(self) -> str:
        """The levels of the usual bands depend on these. How often it measures, the sweep and the table for a moving
        node (its readings are marked) do not change them. The driver is left out, as it may name one radio."""
        plain = ("source", "gain_db", "occupancy_threshold_db", "fft_size", "averages", "spectrum_bins",
                 "calibration_db")
        return fingerprint({**{k: self.config.get(k) for k in plain}, "bands": self.bands})

    def set_moving(self, moving: bool) -> None:
        if moving != self._moving and self._mobile:
            self._moving = moving
            self._switched = True

    def capabilities(self) -> Capabilities:
        return Capabilities(("rf.band_power", "rf.spectrum", "rf.sweep"), timestamp_precision_ms=1000.0,
                            requires_hardware=True, notes="receive-only, aggregate only")

    def _open(self) -> IqSource:
        kind = self.config.get("source", "soapy")
        if kind == "synthetic":
            return SyntheticIq(tones=[(250e3, 0.05)], seed=int(self.config.get("seed", 0)))
        if kind == "file":
            return FileIq(self.config["path"])
        if kind == "soapy":
            return SoapyIq(self.config.get("driver", "driver=bladerf"), self._opened_gain,
                           self.config.get("driver_root"))
        raise ValueError(f"unknown IQ source {kind!r}")

    @property
    def ready(self) -> bool:
        return self._measured

    def stop(self) -> None:
        self._last, self._measured, self._failing = None, False, False  # started again, it measures at once
        self._sweeping, self._sweep_began, self._home_last = False, None, None
        self._swept, self._unread = None, 0
        job = self._job
        if job:
            with self._lock:
                job.cancel.set()
                running = not job.done
            if running:
                job.thread.join(STOP_WAIT_S)
                if job.thread.is_alive():  # the source is in use: the worker closes it when the driver returns
                    _RETIRING[self.node_id, self.sensor_id] = job.thread
                    log.warning("%s: the radio does not answer; its stream is closed when it does", self.sensor_id)
                    super().stop()
                    return
            self._job = None
        self._close()
        super().stop()

    def _close(self) -> None:
        source, self._source = self._source, None  # forgotten even if closing fails
        if source:
            source.close()

    def _read(self, band: dict, n: int) -> tuple[np.ndarray, bool]:
        job = self._job
        try:
            if job:
                job.due = time.monotonic() + read_deadline(n, band["sample_rate"]) + STUCK_S
                if hasattr(self._source, "cancelled"):
                    self._source.cancelled = job.cancel
                if job.cancel.is_set():
                    raise OSError(Reason("SDR read cancelled"))
            return self._source.read(band["center_hz"], band["sample_rate"], n)
        except ValueError:
            raise  # the request cannot be met; the source itself is fine
        except Exception:
            self._close()  # reopen next time (device unplugged and replugged)
            raise

    def _measurement(self, band: dict, n: int, fft: int) -> tuple[np.ndarray, bool, int, bool]:
        """(up to n samples without repeats, overflowed, repeat factor, suspect)."""
        name = band["name"]
        assumed, period = self._factors.get(name, (1, 0))
        # removing held blocks costs up to a period at the edges, so read one more than n * factor
        length = max(n * assumed + period, MIN_DETECT)
        try:
            iq, overflow = self._read(band, length)
        except ValueError:
            if length == n * assumed:
                raise
            iq, overflow = self._read(band, n * assumed)  # a short recording: measure what fits
        clean, factor, suspect, period = undo_repeats(iq)
        needed = max(n * factor + period, MIN_DETECT)
        if factor > 1 and len(clean) < n and needed > len(iq):  # read more; at most twice
            for length in (needed, n * factor):  # a short recording may only hold the second
                if length <= len(iq):
                    break  # as much as that was read already
                try:
                    iq, overflow = self._read(band, length)
                except ValueError:
                    continue
                clean, factor, suspect, period = undo_repeats(iq)
                break
            else:  # too short even for that: report what was read, undo nothing
                clean, factor, suspect, period = iq, 1, True, 0
        if not suspect:
            if factor != self._factors.get(name, (1, 0))[0]:
                if period:
                    log.warning("%s band %s: blocks of %d samples arrive padded with their last value held; "
                                "keeping 1 sample in %d", self.sensor_id, name, period, factor)
                else:
                    log.warning("%s band %s: each sample now arrives %d time(s)", self.sensor_id, name, factor)
            self._factors[name] = (factor, period)
        clean = clean[:n]
        # without the extra period, up to one block can be missing
        if len(clean) < max(fft, min(n, 8 * fft) - period // factor):
            raise TimeoutError(Reason(f"SDR delivered too few distinct samples ({len(clean)} of {n})"))
        return clean, overflow, factor, suspect

    def _band(self, band: dict, n: int, fft: int) -> tuple:
        """(psd, power, floor, occupancy, overflow, factor, suspect) of a band. A band wider than the radio takes at
        once is read slice by slice, and the loudest slice is the band: a transmitter is narrow and in one of them."""
        if self._sweeping and "slices" not in band:
            band = {**band, "center_hz": band["center_hz"] + band["sample_rate"] / 8}
        loudest, lost, repeats, doubted = None, False, 1, False
        # the receiver's own spike is left out of each reading, so a narrow signal right on a slice's centre is not
        # heard: every other pass the slices sit an eighth higher, and the lowest still reaches the band's edge. A band
        # of one slice has no such room: it sits an eighth below, then an eighth above.
        eighth, even = band["sample_rate"] / 8, self._passes % 2 == 0
        moved = eighth if even else (-eighth if len(band.get("slices", ())) == 1 else 0.0)
        for center in [c + moved for c in band["slices"]] if "slices" in band else [band["center_hz"]]:
            if self._source is None:  # closed by a band that failed
                self._source = self._open()
            iq, overflow, factor, suspect = self._measurement({**band, "center_hz": center}, n, fft)
            psd = power_spectrum(iq, fft)
            got = (psd, *measure(psd, float(self.config.get("occupancy_threshold_db", 6))))
            if loudest is None or got[1] > loudest[1]:
                loudest = got
            lost, repeats, doubted = lost or overflow, max(repeats, factor), doubted or suspect
        return (*loudest, lost, repeats, doubted)

    def poll(self, now: datetime):
        job = self._job
        retiring = _RETIRING.get((self.node_id, self.sensor_id))
        if retiring is not None and retiring.is_alive() and job is None:
            raise TimeoutError(Reason("SDR setting switch waiting for the previous receiver to close"))
        if job and job.thread.is_alive():
            if time.monotonic() > job.due:
                raise TimeoutError(Reason("SDR measurement is stuck: a driver call does not return"))
            return []
        if job:
            self._job = None
            if not job.cancel.is_set():  # abandoned by `stop`: neither its events nor its error count
                if job.error:
                    self._failed(job.started)
                    raise job.error
                return self._publish(job.started, *job.result)
        if self._switched:  # only here: a measurement that was under way has been handed out and has set `_last`
            self._switched, self._last, self._home_last = False, None, None
        # During a sweep the usual bands are still measured as often as ever: what the radio records of its place does
        # not stop, so a gap in it does not tell anybody who sees it that a search is going on.
        active = False
        if self._sweep:
            if self._sweep_began is None:
                self._sweep_began = self._clock()
            active = self._clock() - self._sweep_began < float(self._sweep.get("for_s", 1800))
        self._sweeping = False  # the settings of the usual bands, until decided otherwise
        home_s = float(self._now_set("period_s", 60))
        # never two usual rounds in a row: with a short usual period one would always be due, and nothing be searched
        owed = self._home_last is not None and (self._swept is None or self._swept < self._home_last)
        if active and self._home_last is not None:
            self._sweeping = True
            sweep_due = seconds_since(now, self._swept) >= float(self._now_set("period_s", 60))
            # a usual round that is due goes first, unless a round of the sweep is both owed and due
            if seconds_since(now, self._home_last) >= home_s and not (owed and sweep_due):
                self._sweeping = False
            elif not sweep_due:
                return []
        elif not active and seconds_since(now, self._home_last if self._sweep else self._last) < home_s:
            return []
        if self._sweeping:
            self._swept = now
        else:
            self._home_last = now
        blocking = (getattr(self._source, "blocking", False) if self._source
                    else self.config.get("source", "soapy") == "soapy")
        if not blocking:
            try:
                result = self._measure_all(now)
            except Exception:
                self._failed(now)
                raise
            return self._publish(now, *result)
        self._job = job = _Job(now)
        job.thread = threading.Thread(target=self._work, args=(job,), name=f"sdr-{self.sensor_id}", daemon=True)
        job.thread.start()
        return []

    def _work(self, job: _Job) -> None:
        try:
            job.result = self._measure_all(job.started)
            job.error = None
        except Exception as exc:  # noqa: BLE001 - raised again by the next poll
            job.error = _to_raise_later(exc)
        finally:
            with self._lock:
                job.done = True
                if job.cancel.is_set():
                    try:
                        self._close()
                    except Exception as exc:  # noqa: BLE001 - nobody is left to tell
                        log.warning("%s: closing the radio failed: %s", self.sensor_id, type(exc).__name__)

    @property
    def fault_pending(self) -> bool:
        """What a sweep reads is no recovery while the usual bands fail: the health would go back and forth, but only
        during a sweep, and so tell of it."""
        return self._sweeping and not self._measured

    def _failed(self, when: datetime) -> None:
        """A round failed before anything was measured: not `ready`. The first failure is retried at once (the
        radio may just have been plugged in); one that follows another waits a period, as after a partial round."""
        self._measured = False
        if self._failing:
            self._last = when
        else:
            self._home_last = None  # the first failure is retried at once, also where that time gates the round
        self._failing = True

    def _publish(self, when: datetime, events: list, worst: int, error: Exception | None) -> list:
        """Hand out a round. With `error`, a band failed after `events` were measured."""
        if self._sweeping:  # a round of the sweep says nothing of the sensor's health (ADR-0047)
            return events
        if worst > 1:
            self.health.resource["repeat_factor"] = float(worst)
        else:
            self.health.resource.pop("repeat_factor", None)
        # after a failed band too the next try is a period later, but quiet polls until then must not count as
        # recovery: not `ready` until a whole round succeeds
        self._last, self._measured = when, error is None
        if error is None:
            self._failing = False
        self.health.events_emitted += len(events)
        if error:
            error.partial_events = events  # the supervisor keeps them
            raise error
        return events

    def _measure_all(self, now: datetime) -> tuple[list, int, Exception | None]:
        """(events, largest repeat factor, what ended the round early) for all bands.

        A failure before anything was measured is raised.
        """
        moving = self._moving  # once: gain and bands of one round come from the same table
        gain = self._now_set("gain_db", moving=moving)
        if self._source is not None and (self._mobile or self._sweep) and gain != self._opened_gain:
            self._close()  # the gain is set when the radio is opened
        if self._source is None:
            self._opened_gain = gain
            if not self._sweeping:  # a sweep opens it with its first band, where a failure is caught
                self._source = self._open()
        fft = int(self.config.get("fft_size", 1024))
        n = fft * int(self.config.get("averages", 64))
        bins = int(self.config.get("spectrum_bins", 128))
        offset = self.config.get("calibration_db")
        events = []
        worst = 1
        failed = None  # why a band of the sweep could not be read
        bands = self._now_set("bands", self.bands, moving)
        began = self._clock()
        self._passes += self._sweeping
        for band in bands:
            # A sweep tunes an eighth of the width above the centre: what is left out around the tuned frequency (the
            # receiver's own spike) must not be the very frequency that was asked for.
            try:
                psd, power, floor, occupancy, overflow, factor, suspect = self._band(band, n, fft)
            except Exception as exc:  # noqa: BLE001 - raised by `_publish`, after what was measured
                if self._sweeping:  # the other bands are still searched
                    failed = type(exc).__name__
                    continue
                if not events:
                    raise
                return events, worst, _to_raise_later(exc)
            worst = max(worst, factor)
            flags = ([] if offset is not None else ["uncalibrated"]) + (["overflow"] if overflow else [])
            score = 1.0
            if factor > 1:
                flags.append("rate_corrected")
                score = 0.8
            if suspect:
                flags.append("rate_suspect")
                score = 0.5
            if overflow:
                score = 0.5
            common = dict(sensor_id=self.sensor_id, node_id=self.node_id, when=now,
                          adapter=self.adapter_name, adapter_version=self.adapter_version,
                          synthetic=self.synthetic, quality_flags=flags,
                          quality_score=score, stage="aggregate",
                          privacy_class="public", timestamp_uncertainty_ms=1000.0)
            shift = offset or 0.0
            if self._sweeping:  # a level to search by, seen by operators only and kept for days
                common["when"] = now + timedelta(seconds=max(0.0, self._clock() - began))  # a pass takes seconds
                events.append(make_event(event_type="rf.sweep", retention_category="short", metadata={
                    "band": band["name"], "center_hz": band["center_hz"], "power_dbm": round(power + shift, 2),
                    "occupancy": round(occupancy, 3), "band_count": len(bands)}, **common))
                continue
            events.append(make_event(event_type="rf.band_power", metadata={
                "band": band["name"], "center_hz": band["center_hz"], "bandwidth_hz": band["sample_rate"],
                "power_dbm": round(power + shift, 2), "noise_floor_dbm": round(floor + shift, 2),
                "occupancy": round(occupancy, 3)}, **common))
            if bins:
                grouped = psd[: len(psd) // bins * bins].reshape(bins, -1).sum(axis=1)
                events.append(make_event(event_type="rf.spectrum", retention_category="short", metadata={
                    "band": band["name"], "center_hz": band["center_hz"], "span_hz": band["sample_rate"],
                    "bins_dbm": [round(float(v) + shift, 1) for v in db(grouped)]}, **common))
        if self._sweeping:
            # Never raised: health that came and went only while searching would tell anybody who sees it of the
            # search. The dashboard says what is not being read (`band_count`, or nothing at all).
            unread = len(bands) - len(events)
            if unread and unread != self._unread:
                log.warning("%s: %d of %d bands of the sweep cannot be read (%s)",
                            self.sensor_id, unread, len(bands), failed)
            self._unread = unread
        return events, worst, None
