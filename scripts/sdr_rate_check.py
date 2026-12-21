"""Receive-only diagnostic: does the SDR deliver each sample more than once?

    PYTHONPATH=packages/event-schema:packages/plugin-sdk:adapters/sdr python scripts/sdr_rate_check.py

Reads 262144 samples at 915 MHz for each of 1, 2 and 5 MSPS through the adapter's SoapySDR source and
prints one JSON object per rate, then runs one `SpectrumAdapter.poll` and prints what it would publish.
It only ever receives. No sample is printed, stored or sent: only counts, shares and band aggregates.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import numpy as np
from signalweave_adapter_sdr.spectrum import SoapyIq, SpectrumAdapter, repeat_structure, undo_repeats

CENTER_HZ = 915e6
RATES = (1e6, 2e6, 5e6)
SAMPLES = 262144


def describe(iq: np.ndarray) -> dict:
    """Numbers about how samples repeat. Nothing here can be turned back into samples."""
    same = iq[1:] == iq[:-1]
    changes = np.flatnonzero(~same) + 1
    _, phase, _ = repeat_structure(iq)
    kept, factor, suspect, period = undo_repeats(iq)
    runs = np.diff(np.concatenate(([0], changes, [len(iq)])))[:64]  # the first run may be a partial one
    lengths, counts = np.unique(runs, return_counts=True)
    whole = np.diff(changes)  # every complete run in the buffer
    mode = int(np.bincount(whole).argmax()) if len(whole) else 0
    return {
        "samples": len(iq),
        "adjacent_equal_share": round(float(same.mean()), 4) if len(same) else 0.0,
        "gcd": int(np.gcd.reduce(np.diff(changes))) if len(changes) > 1 else 0,
        "factor": factor,
        "phase": phase if factor > 1 and not period else 0,
        "held_block_period": period,
        "kept_share": round(len(kept) / len(iq), 4),
        "suspect": suspect,
        "run_lengths_first_64": {int(length): int(count) for length, count in zip(lengths, counts, strict=True)},
        "runs_not_multiple_of_mode": int(np.count_nonzero(whole % mode)) if mode else 0,
    }


def emit(record: dict) -> None:
    print(json.dumps(record), flush=True)


def failure(exc: Exception) -> str:
    return type(exc).__name__  # a driver message can include serial numbers


def check_rates(driver: str, rates, strict: bool) -> bool:
    try:
        source = SoapyIq(driver)
    except Exception as exc:  # noqa: BLE001 - a diagnostic reports whatever goes wrong
        emit({"step": "open", "error": failure(exc)})
        return False
    ok = True
    try:
        for rate in rates:
            record: dict = {"step": "read", "sample_rate": rate, "center_hz": CENTER_HZ}
            started = time.monotonic()
            try:
                iq, overflow = source.read(CENTER_HZ, rate, SAMPLES)
                record.update(describe(iq), overflow=overflow, missing_samples=None, calibrated=False)
                record["clean_read"] = (len(iq) == SAMPLES and not overflow and not record["suspect"]
                                        and record["factor"] == 1 and not record["held_block_period"])
                if strict and not record["clean_read"]:
                    ok = False
            except Exception as exc:  # noqa: BLE001 - the other rates are still worth trying
                record["error"], ok = failure(exc), False
            record["wall_s"] = round(time.monotonic() - started, 3)
            emit(record)
    finally:
        source.close()
    return ok


def check_adapter(driver: str, rate: float, strict: bool) -> bool:
    band = {"name": "ism_915", "center_hz": CENTER_HZ, "sample_rate": rate}
    adapter = SpectrumAdapter("sdr-check", "sdr-check", {"source": "soapy", "driver": driver, "bands": [band]})
    record: dict = {"step": "adapter_poll"}
    started = time.monotonic()
    try:
        now = datetime.now(timezone.utc)
        events = adapter.poll(now)
        while not events and time.monotonic() - started < 120:  # measured off the poll thread
            time.sleep(0.05)
            events = adapter.poll(now)
        if not events:
            record["error"] = "no result within 120 s"
        record["events"] = [{"event_type": e.event_type, "metadata": e.metadata, "quality": e.quality}
                            for e in events]
    except Exception as exc:  # noqa: BLE001
        record["error"] = failure(exc)
    finally:
        adapter.stop()
    record["repeat_factor"] = adapter.health.resource.get("repeat_factor", 1.0)
    record["wall_s"] = round(time.monotonic() - started, 3)
    emit(record)
    if strict:
        flags = {f for event in record.get("events", []) for f in event["quality"]["flags"]}
        if record["repeat_factor"] != 1 or flags & {"overflow", "rate_suspect", "rate_corrected"}:
            return False
    return "error" not in record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--driver", default="driver=bladerf", help="SoapySDR device arguments")
    parser.add_argument("--msps", type=int, choices=(1, 2, 5, 10, 20, 30), help="test one requested rate")
    parser.add_argument("--strict", action="store_true", help="fail on padding, suspect rate or overflow")
    args = parser.parse_args(argv)
    rates_ok = check_rates(args.driver, (args.msps * 1e6,) if args.msps else RATES, args.strict)
    adapter_ok = check_adapter(args.driver, (args.msps or 2) * 1e6, args.strict)
    if args.strict:
        emit({"step": "verdict", "stream_check": "pass" if rates_ok and adapter_ok else "fail",
              "calibration": "unverified", "timestamp_continuity": "requires separate metadata check"})
    return 0 if rates_ok and adapter_ok else 1


if __name__ == "__main__":
    sys.exit(main())
