"""B3 on the Pi: CPU cost of the spectrum aggregation (FFT-bin power, noise floor, occupancy).

Input is synthetic noise, so this measures only the processing, not the radio read or the int16 to complex conversion.
Prints one JSON object. Run with PYTHONPATH set as in the container image (adapters/sdr, packages/*).
"""
import json
import statistics
import time

import numpy as np
from signalweave_adapter_sdr.spectrum import DEFAULT_BANDS, measure, power_spectrum

rng = np.random.default_rng(1)
rows = []
for fft, averages in ((1024, 64), (4096, 64), (1024, 512)):
    n = fft * averages
    iq = (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(np.complex64)
    costs = []
    for _ in range(40):
        c = time.process_time()
        measure(power_spectrum(iq, fft), 6.0)
        costs.append(time.process_time() - c)
    costs.sort()
    median = statistics.median(costs)
    rows.append({"fft_size": fft, "averages": averages, "samples": n, "median_ms": round(median * 1000, 2),
                 "p95_ms": round(costs[int(0.95 * len(costs)) - 1] * 1000, 2),
                 "core_fraction_one_band_1hz": round(median, 4),
                 "core_fraction_default_bands_1hz": round(median * len(DEFAULT_BANDS), 4)})
print(json.dumps({"input": "synthetic complex64 noise", "default_bands": len(DEFAULT_BANDS), "rows": rows}))
