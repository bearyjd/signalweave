# Pi 5 short hardware run, 2026-12-20 UTC

SignalWeave e209080. This is a shortened rehearsal. No changes to feature status or the benchmark log.
[Stage results](SUMMARY.md) · [Measurements](results.json)

## Test setup

The Pi used a fresh source archive, its existing Python environments and a newly compiled receive-only rxbench.
The workstation built a dedicated Podman image from the same revision. The temporary runner used a separate
Compose project, image tag and Pi paths to preserve existing edge data. It kept the quick timings and verdict
thresholds. The TLS broker carried synthetic edge events only. Camera, GPS and radio checks ran separately
from the event pipeline. No camera images, GPS positions or raw RF samples were saved.

## Physical sensors

- **Camera, experimental.** The HP webcam and YOLOX Nano processed 474 frames at 640 × 480 in 60 seconds.
  Median inference took 44.1 ms and p95 took 72.5 ms. No poll exceptions. There were no ground-truth labels
  for measuring accuracy. The harness reads health after stopping the adapter. [Camera counters](camera.log)
- **GPS, hardware-dependent.** The u-blox 7 and gpsd produced 29 real adapter reports over 60 seconds.
  Every report had the no_fix flag and none reported PPS. Position and GPS timing remain unverified.
  [GPS counters](gps.log)
- **Radio, experimental.** At 1, 5, 10 and 20 MSPS the receiver delivered about four times the requested sample
  count. At 30 MSPS it delivered 92.535 MSPS, 3.08 times the request. That failed the runner's comparison
  with the low-rate ratio. This comparison cannot quantify loss of unique samples. A separate SoapySDR check
  at 1, 2 and 5 MSPS found a fourfold repeat factor, a held-block period of 2,032 samples, 25% retained and
  overflow at every rate. The 2 MSPS adapter flagged uncalibrated, overflow and rate_corrected.
  No rate is certified lossless. [Adapter and rate aggregates](soapy.jsonl)
- **Thermal check.** During the short four-worker load, the peak was 59.3 °C and minimum input was 5.135 V.
  No throttle bits appeared. Camera and GPS checks overlapped the idle window, so it is unsuitable for
  idle comparisons. The synthetic spectrum calculation excluded radio I/O.

## End-to-end check

A temporary viewer opened the isolated dashboard in Chromium using the test server's private certificate
with browser certificate checking disabled. Four live sensors from node-pi matched four simulated badges.
The feed displayed 23 rows. The first-run endpoint reported 38 simulated and zero real events at that instant.
[Dashboard counts](browser.log)

## Outage and short soak results

The first 40-second broker stop coincided with zero backlog growth. This correctly failed the recovery
test's minimum three-event growth rule. The simulated GPS and SDR default to 60-second periods.
The second outage included a forced stop and restart of the test edge. Eight events queued, and the
backlog fell to at most five within five seconds of restart. Core held all 55 tracked events after recovery.

The 90-second soak ran three receive chunks alongside the simulated edge, with no edge restarts or
new throttle flags. All 64 cumulative event IDs were present in core. The outage list was empty despite
the startup log announcing a 45-second interval. The quick soak is shorter than the runner's required
remaining time for an outage. Only the separate recovery stages exercised broker failure.

The three actual receive windows totaled 67.0 seconds. The 90 seconds include scheduling overhead.

## Recovery repeat

[Repeat summary](../e209080-recovery/SUMMARY.md) · [Delivery checks](../e209080-recovery/results.json)

A fresh isolated stack repeated both 40-second outages with only the simulated GPS period changed
from 60 to 5 seconds. Verdict thresholds stayed unchanged. The first outage queued eight events.
The second queued fifteen and included a forced edge restart. Both backlogs reached at most five at
the first five-second check. Core held all 89 distinct event IDs at the final check, with zero missing
acknowledged events. This repeat used synthetic inputs and did not test a physical cable pull, power
cycle, USB removal or a long soak.
