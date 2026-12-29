# Hardware notes

> **The first benchmark results are recorded (2026-12-14); no feature is `proven` on hardware.** The tables below that do not say
> otherwise come from general knowledge and must be verified against vendor docs and measured; see
> research/HARDWARE-BENCHMARKS.md for the test plan and the results log.

## Measured and not measured on the Pi 5

| Item | What is known | Basis |
|---|---|---|
| OS, power at idle, Landlock | The preflight row of 2026-12-13. The kernel has **no Landlock**, so `type = "isolated"` plugins refuse to start (ADR-0011); seccomp is present | Recorded in the results log (a preflight, not a benchmark) |
| bladeRF FPGA image | A bladeRF 2.0 micro xA9 needs `hostedxA9.rbf`; v0.14.0 loaded by the host from `~/.config/Nuand/bladeRF/` works without root (docs/PI-CHECKLIST.md) | B1, 2026-12-14 (firmware 2.6.0, FPGA 0.14.0, libbladeRF 2.5.0) |
| Delivered sample rate | **With FPGA 0.14.0 the delivered sample count was 4x the requested rate**, with a receive-only counting tool (`scripts/pi/rxbench.c`) that never looks at sample values | B2: exactly 4.00x at 1, 5, 10 and 20 MSPS requested, no read errors; 30 MSPS requested loses samples (92.6 MSPS carried) |
| What the extra samples are | Through SoapySDR at 1 and 2 MSPS: blocks of 2032 samples, 508 real ones and then the last value held for 1524 more (75% adjacent-equal). Cause: FPGA 0.14.0 is older than firmware 2.6.0 needs (see Matched radio stack). With libbladeRF's plain format it is 512 real and 1536 held in every 2048, so the padding is below SoapySDR; in the metadata format only the real message is timestamped (2026-12-15) | Sample-level capture, `research/overnight/20261214T033340Z-w1/` |
| USB 3 ceiling | Delivery tops out at about 92 MSPS (about 370 MB/s at 4 bytes per sample). 4x a 30 MSPS request is above that, so it cannot all be carried | B2 |
| SoapySDR adapter on the real radio | Runs at 2 MSPS. It detects the held blocks, keeps one quarter of the samples and flags `rate_corrected` (both reads also had `overflow`). By the radio's sample counter the kept blocks are contiguous at 1 and 2 MSPS; at 5, 10 and 20 MSPS all steps but two were as expected in 10 s each (a jump just after the stream starts, which lies inside a measurement, and one step one count short). In very quiet input a moderate share of randomly duplicated samples is not reported (synthetic). No known signal has been used, so levels and spectrum stay uncalibrated and unvalidated. Reads stalled at 5 MSPS while the adapter retuned a running stream; each read now sets up a stream of its own and closes it afterwards, so it never retunes a running one and nothing streams in between (with the first form of that fix, at 5 MSPS, 0 of 120 trials of 3 measurements had a failure, against 31 of 120 before). Measurements are still flagged `overflow`: in the metadata format libbladeRF reports an overrun on every read of this padded stream | Rate checks and one 30-minute end-to-end run, 2026-12-14; not a benchmark |
| Matched radio stack | FPGA 0.16.0 with libbladeRF 2.6.0 and a SoapySDR module built for it: clean in short checks at 1, 2 and 5 MSPS ([measurements](../research/overnight/20261221-radio-comparison/README.md), [setup](INSTALL.md#radio-bladerf-receive-only)); experimental | 2026-12-21 |
| Radio sweep | One pass took about 10 s on a Pi 5 with a bladeRF; levels uncalibrated, no known transmitter; experimental | Benchmark log, 2026-12-27 |
| Sustained receive, FFT CPU cost, broker outages, power and thermal, soak | 3 h receive at 10 MSPS clean; FFT about 0.4% of a core on synthetic input; broker stopped 4 times and edge killed once with nothing lost; max 67.5 C under load, never throttled | B2, B3, B8/B10, B9, partial B4 |
| Live camera with the real detector | Through the camera adapter (YOLOX-nano, one USB webcam, 640x480 YUYV), polled once a second: see "Live camera cost" below. One person walked past once and was counted once (entered, then exited after 4.5 s in view), with nothing else counted in the 26 minutes before; **one trial, not a detection rate** | Eleven 60 s runs, six at 7.5 fps and five at 30 fps, 2026-12-15; not a benchmark |
| Camera accuracy, GPS and PPS, cable or USB pull, power cycle | Not measured | B5, B6, B7, B10 |

The SDR adapter stays **experimental** and nothing about the radio is `proven`. The same holds for the camera.

## Live camera cost

A live source is detected and tracked at the camera's rate, up to `max_fps` (default 8). CPU here is for the whole
measuring process, in percent of one core (400 is all four).

The detector now tells onnxruntime's idle threads not to spin between frames. Pi 5, 2026-12-15, `max_fps` 8, three
60 s runs for each cell, old and new code in turn, room dark (mean brightness 2 to 3 of 255):

| Camera | Processed/s (both) | CPU, spinning | CPU, not spinning | Median detection, spinning / not | p95, spinning / not |
|---|---|---|---|---|---|
| 7.5 fps | 7.5 | 162 to 163% | 101 to 105% | 36.0 to 36.3 / 43.3 to 44.2 ms | 36.7 to 41.8 / 46.7 to 47.7 ms |
| 30 fps | 8.0 | 179 to 181% | 113 to 119% | 37.5 to 37.9 / 43.9 to 44.8 ms | 38.3 to 42.3 / 47.2 to 47.8 ms |

At 8 a second a frame is due every 125 ms. Detections run back to back (three runs of 100 on a synthetic image) took a
median of 35.4 to 35.6 ms with spinning and 37.2 to 37.6 ms without.

The table below is from earlier the same day, **with the threads still spinning**, so its CPU figures are higher than
today's code gives; only the `max_fps` 8 row has been measured again. Eleven 60 s runs, one for each filled cell and
one at each camera rate for a first try without spinning.

| `max_fps` | Camera at 7.5 fps: processed/s, CPU | Camera at 30 fps: processed/s, CPU |
|---|---|---|
| 2 | 2.0, 46% | not run |
| 4 | 4.0, 89% | 4.0, 94% |
| 5 | 5.0, 109% | 5.0, 116% |
| 8 | 7.5, 162% | 8.0, 180% |
| 1000 (no cap) | 7.5, 163% | 26.3, 397% |

Peak RSS 117 to 120 MiB, median detection 36 to 38 ms, `poll` at most 0.2 ms (after a 10 s warm-up), stopping at most
0.12 s, no throttle bits, 56 C at the end. The webcam delivers 7.5 fps in dim light because of its automatic exposure;
for the 30 fps column `exposure_dynamic_framerate` was set to 0 and restored afterwards.

Why 8 (calculation, not measured): the tracker matches two boxes of one size only if the second has moved less than
two thirds of the box width. Someone 0.5 m wide walking across at 1.4 m/s needs a detection about every 0.24 s. A cap
of 5 on a 7.5 fps camera leaves gaps of 0.13 and 0.27 s in turn; 8 leaves 0.13 s. A lower cap saves CPU and misses
faster movement. Since ADR-0036 this holds for the first two detections of somebody only: after that the tracker also
looks where the person's own speed leads.

The first try without spinning, at `max_fps = 5`, took 68 to 74% of a core instead of 109 to 116%, and a detection 40
to 47 ms instead of 36 to 38 ms.

## Concerns to verify

| Item | Concern to verify | Plan |
|---|---|---|
| Raspberry Pi 5 (64-bit OS) | USB 3 bandwidth shared across ports?; USB power budget with bladeRF + webcam + GPS; thermal throttling under sustained load; active cooling | Powered hub or official 27 W PSU; measure |
| Nuand bladeRF | Exact model (x40/x115, 2.0 micro xA4/xA9) determines USB 3 requirement, FPGA image, max sample rate; firmware version; udev rules | `bladeRF-cli -p`, `-e version`; record in benchmarks |
| Sustained sample rate on Pi 5 | USB 3 host controller + libusb + CPU; drops/overruns | Benchmark rates 1-30 MSPS, count overruns for 10 min each |
| USB GPS (+PPS) | Many USB GPS pucks expose no PPS to the host; PPS needs a GPIO/serial DCD line | Check device; else use GPS for location only and NTP/chrony for time |
| USB webcam (V4L2) | Pixel formats (MJPEG vs YUYV), USB bandwidth, low-light, stable `/dev/v4l/by-id` | `v4l2-ctl --list-formats-ext`; udev symlinks |
| Wi-Fi/BLE onboard | Monitor mode not generally supported on onboard chip; BLE scanning exposes addresses -> lab/aggregate only | Treat as aggregate/enrolled-only |
| Storage | SD wear from SQLite writes | NVMe/SSD or log2ram + periodic sync; WAL mode |
| AI accel (Coral, Hailo, Pi AI Kit) | Driver support, model compatibility, ARM64 containers | Evaluate after CPU baseline |

## From upstream documents (checked 2026-12-11, not tested)
Sources are in research/ARM64-AND-RESOURCES.md.
- **USB power**: a Pi 5 gives its USB ports 600 mA unless the supply can deliver 5 A. A bus-powered bladeRF
  needs the 27 W supply, or its own 5 V input.
- **Page size**: Pi 5 kernels default to 16K pages, which some software does not handle; `kernel8.img` is the
  4K fallback.
- **Coral**: Frigate no longer recommends it for new installs and `pycoral` is archived. Prefer Hailo if an
  accelerator is needed.

## Future sensors (evaluate, not committed)
RTL-SDR (cheap, 8-bit, ~2.4 MSPS stable), extra bladeRFs, external Wi-Fi adapters (lab), PoE/RTSP cameras
(preferred over USB for placement), mmWave presence (e.g. LD2410-class), thermal (MLX90640-class),
contact sensors via Zigbee/HA, weather stations, non-speech acoustic classifiers (privacy review first).

## GPS necessity for fixed nodes
Position is static config; GPS is only worthwhile for time. With a good LAN NTP source plus chrony,
millisecond accuracy is enough for activity analytics. GPS+PPS matters mainly for multi-node RF timing
experiments (microsecond-level) and for nodes that run offline for long periods.

## Stable device naming
Use udev rules keyed on vendor/product/serial (`infrastructure/udev/`): `/dev/signalweave/gps0`,
`/dev/signalweave/cam0`. Rules are placeholders until real device IDs are captured.

## Bring-up order (suggested)
Stop at the first failure and record it in research/HARDWARE-BENCHMARKS.md. Nothing is `proven` until its
result is logged there. Everything stays receive-only; do not start a camera or radio capture before the
site questions in docs/PRIVACY.md are settled for that place.

1. **Power and thermal (B9)**: boot the Pi 5 on the 27 W supply, check `vcgencmd get_throttled` at idle.
2. **GPS (B7)**: `gpsd` fix, whether PPS reaches the host, chrony offset over 24 h. Gives a trustworthy clock.
3. **Edge on the Pi, no sensors**: run the simulated adapters through the real broker; confirm spool and
   delivery (B8, B10), and that the server's dashboard shows the node.
4. **Webcam (B5)**: formats and fps, stable `/dev/signalweave/cam0`, then the real detector (B6) on recorded
   test clips of your own property. Check the zone map in the dashboard against what the camera sees.
   Somebody is in the zone where the feet are, the middle of the lower edge of the box. If the lower edge of the picture
   cuts the feet off, that edge counts, so draw a zone for people close to the camera all the way down to it: with a gap,
   somebody whose feet come and go at the edge may not be counted. Draw a zone that is not to be reported (`masked_zones`)
   down to the edge too, and list it before every zone that overlaps it: feet that are seen go to the first zone in the list.
   A camera with such a zone gives nobody a new zone while the feet are cut off, so that no guess tells of somebody in there
   under the name of the zone beside it; the same goes for a camera that runs as an isolated plugin. Nor does it follow anybody by speed (ADR-0036), so who passes quickly is often missed. Whoever walks out of such a zone
   and is gone again within about 3 s is not reported in the zone beside it (with an isolated plugin: who crosses any two zones that quickly). With both kinds of camera, and up to camera version 0.0.1, somebody whose feet were cut off for the whole visit was not
   counted at all.
5. **bladeRF (B1-B3)**: identify, then short receive-only runs at rising sample rates, counting overruns.
6. **All together (B4)**: camera, GPS and SDR at once for several hours; then pull a USB device and kill the
   broker (B10).

A fill-in version of this order, with pass criteria, is in docs/PI-CHECKLIST.md; `scripts/pi_preflight.py` collects the starting facts without opening any device.
