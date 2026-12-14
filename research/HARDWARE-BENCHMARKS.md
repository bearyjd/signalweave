# Hardware benchmarks

**No hardware benchmarks have been run.** This file is the protocol and the (empty) results log.

## Protocol (run on the target Pi 5 and the server; record OS, kernel, firmware, power supply, cooling)

| ID | Test | Method | Pass criterion (proposed) |
|---|---|---|---|
| B1 | bladeRF identify | `bladeRF-cli -p`, firmware/FPGA versions | Model + versions recorded |
| B2 | SDR sustained RX | RX at 1, 5, 10, 20, 30 MSPS for 10 min each; count overruns/dropped buffers; CPU, temp | Zero overruns at the rate we advertise |
| B3 | SDR aggregate pipeline | FFT-bin power + occupancy at N Hz | < 50% of one core |
| B4 | USB contention | bladeRF + 1080p webcam + GPS simultaneously | No drops in B2 criterion |
| B5 | Webcam | formats, fps, latency; MJPEG decode cost | >= 15 fps at 720p |
| B6 | Detector | ONNX Runtime CPU on Pi 5 with 2-3 candidate models: fps, mAP on own clips | Decide edge vs server |
| B7 | GPS | Fix time, PPS availability, chrony offset/jitter over 24 h | Record offset and jitter |
| B8 | Spool/disk | Sustained events/s on SD vs SSD; WAL growth | No loss at 10x expected rate |
| B9 | Power/thermal | Idle/load draw, throttling flags (`vcgencmd get_throttled`) | No throttling at steady state |
| B10 | Recovery | Pull USB device, kill broker, power-cycle | Adapter re-attaches, spool drains |

## Results log

| Date | Test | Hardware/firmware | Result | Notes |
|---|---|---|---|---|
| 2026-12-13 | Step 0 preflight (not a benchmark) | Raspberry Pi 5 Model B Rev 1.1, 8 GB, bootloader 2026-05-11, Raspberry Pi OS Lite 64-bit (Debian 13), kernel 6.18.65+rpt-rpi-2712, 119 GB SD card, 27 W supply negotiated (5 A) | Recorded | Idle only: `get_throttled=0x0`, 40 C. No USB device present besides the root hubs (bladeRF, GPS and webcam not detected), no display detected on either HDMI port, gpsd/chrony/bladeRF tools not installed. **The kernel is built without Landlock (`CONFIG_SECURITY_LANDLOCK` not set, `lsm=capability`), seccomp is present.** B9 is not done: it needs 30 min under load. |

## Development-machine measurements (not target hardware)
| Date | What | Machine | Result |
|---|---|---|---|
| 2026-12-11 | YOLOX-nano 416, ONNX Runtime CPU, one 768x576 image, 50 runs incl. pre/post-processing | i9-12900H | 18.4 ms (1 thread), 9.8 ms (4 threads) |

A Pi 5 is expected to be several times slower; measure it (B6).

## Simulation-only measurement (not hardware)
Authoring machine, Python 3.12, one simulated day with four adapters at 60 s ticks (~1 s wall per
simulated day end-to-end including JSON Schema validation and SQLite writes). Not representative of a Pi.
