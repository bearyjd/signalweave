# Hardware benchmarks

**Hardware benchmarks run so far (2026-12-14, one Pi, one bladeRF): B1, B2 (partly failed), B3, B9, B8/B10 (broker stop and edge kill, not the cable pull), a partial B4 soak, and one 30-minute end-to-end run.** Not run: B5 webcam, B6 detector, B7 GPS (those devices are not plugged in). Raw files: `research/overnight/20261214T033340Z/` (results.json, run.log, per-run progress logs, sysmon.csv). This file is the protocol and the results log.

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
| 2026-12-14 | B1 identify | Raspberry Pi 5 Model B 8 GB, Pi OS (Debian 13) desktop session, kernel 6.18.65+rpt-rpi-2712, 27 W supply (5 A negotiated), SD card, no fan information recorded; bladeRF 2.0 micro xA9 (301 KLE), firmware 2.6.0-git-09c82087, FPGA 0.14.0 (host-loaded), libbladeRF 2.5.0, cli 1.9.0 | Recorded | SuperSpeed on USB bus 2. The FPGA image is not in the Debian packages (they only download it): the host loaded hostedxA9.rbf v0.14.0 from nuand.com, kept in `~/.config/Nuand/bladeRF`. libbladeRF warns that firmware 2.6.0 is newer than its compatibility table. Observed only, no raw record kept: that the download's checksum matched the one in the Debian postinst, and that the packages carry no FPGA image. |
| 2026-12-14 | B9 power and thermal (30 min, 4 busy processes) | same Pi | No throttling | Idle 5 min: max 49.4 C. Load 30 min: max 67.5 C, mean 64.6 C, 5 V rail min 5.12 V, `get_throttled` 0x0 throughout, load average reached 4.1. No fan or power draw recorded, one run. |
| 2026-12-14 | B2 receive-only sweep, 10 min per rate (SC16, plain format, C program `scripts/pi/rxbench.c`) | same | **FAIL at 30 MSPS requested, clean up to 20; INCONCLUSIVE as a claim** | Up to 20 MSPS requested: no read errors, no gap over 50 ms (longest 17 ms at 1 MSPS, 8 ms at 20), delivered rate steady to 0.03%, CPU of one core 1.1% / 5.3% / 10.3% / 20.5% at 1 / 5 / 10 / 20 MSPS. 30 MSPS: the bus carried 92.6 MSPS where 120 was needed: samples lost. **The radio delivers exactly 4.00x the requested rate** so the effective limit is about 23 MSPS requested. This tool never looks at sample values. A separate capture through SoapySDR at 1 and 2 MSPS shows a repeated-sample share of 0.75 (`research/overnight/20261214T033340Z-w1/structure.jsonl`). Cause unknown (suspects: libbladeRF 2.5.0 with firmware 2.6.0, FPGA 0.14.0). The library's timestamp metadata mode could not be used here (timestamped reads failed with TIME_PAST: observed only, no raw record kept), so loss is inferred from stalls, errors and delivered-rate stability, not from a hardware overrun flag. |
| 2026-12-14 | B3 spectrum aggregation cost (synthetic input, processing only) | same | 0.4% of one core | Default config (fft 1024, 64 averages, 2 bands, 1 update/s): 1.83 ms per band update, 0.37% of a core; 4096 x 64: 7.8 ms, 1.6%; 1024 x 512: 13.0 ms, 2.6%. Radio read and int16 conversion not included. |
| 2026-12-14 | B8/B10 broker stop (`podman stop -t 5`) and edge kill (simulated edge on the Pi, real TLS broker on the workstation over the LAN) | same | Pass | Two 2-minute broker outages: backlog reached 7 and 14 events, backlog at 5 or fewer within 5 s of the restart; the edge was SIGKILLed half way through the second outage and restarted: the spool kept its rows. 80 events produced, 80 in core, 0 acknowledged-but-missing. Not tested: pulling the network cable (needs a person or sudo), power-cycling the Pi. |
| 2026-12-14 | Soak, partial B4 (bladeRF receive at 10 MSPS requested + the edge process; no camera, no GPS), 3 h | same | Pass | Six receive runs (5 x 30 min, 1 x 26 min): 0 read errors, 0 gaps over 50 ms (longest 7.4 ms), CPU 10.2-10.3% of one core, delivered 4.00x as in B2. Two more 2-minute broker outages (backlog 7, backlog at 5 or fewer within 5 s). 848 events produced, 848 in core, 0 acknowledged-but-missing: a cumulative count over B8/B10 (80 of them) and this soak, not 3 h alone; edge never restarted (RSS 37.7 MB). SoC max 57.6 C, no throttle bits, 5 V min 5.10 V. The script as run did not apply its thermal stop inside the soak loop. |
| 2026-12-14 | SDR rate check through SoapySDR (`scripts/sdr_rate_check.py`, not a numbered benchmark) | same Pi and radio; `python3-soapysdr` 0.8.1 unpacked into the home directory with `apt-get download` and `dpkg -x` (not installed) | Held blocks seen and removed; **experimental** | At 1 and 2 MSPS the stream is blocks of 2032 samples: 508 real, then the last value held 1524 times. This refines the "3 of 4 samples repeated" reading above. With the adapter's held-block removal the check reports period 2032, kept share 0.25, `rate_corrected` and `overflow`; the 2 MHz spectrum then has a flat noise floor rolling off at the 1.6 MHz filter edges, and the centre spike drops from -23 to -51 dBm (uncalibrated). 5 MSPS: read times out (55308 of 262144 samples in 4 s). Block continuity in time not tested; no signal generator, so no level or frequency accuracy claim. |
| 2026-12-14 | End to end, 30 min (`scripts/pi_quickstart.py --sdr soapy`, commit 3bef0c6): server stack on the workstation, edge on the Pi over TLS, real bladeRF 2 MSPS band at 915 MHz, **simulated** GPS, camera and weather | same Pi and radio, FPGA 0.14.0; SoapySDR Python binding unpacked in the home directory | Six checks passed; **experimental** | Node reported and fresh. 30 `rf.band_power` events from the radio, all flagged `uncalibrated`, `overflow`, `rate_corrected`, `power_dbm` -34.8 to -34.3 (uncalibrated, so not a real level). 801 events from simulated adapters, all marked synthetic. A settings push switched a sensor off and on. Dashboard smoke 43 of 43. 880 spool rows, all in core, backlog 0. Edge, sampled every 5 min: at most 56.9 MiB RSS, 3.3% of one core (3.18% since start), no throttle bits, at most 47.7 C. The dashboard smoke's viewer-handover check was not part of this run. One run; no outage, reboot or camera. Run files, with the radio serial redacted and progress zeros removed: `research/overnight/20261214T090948Z-w8/`. |

## Development-machine measurements (not target hardware)
| Date | What | Machine | Result |
|---|---|---|---|
| 2026-12-11 | YOLOX-nano 416, ONNX Runtime CPU, one 768x576 image, 50 runs incl. pre/post-processing | i9-12900H | 18.4 ms (1 thread), 9.8 ms (4 threads) |
| 2026-12-14 | One-year summary (`scripts/bench_summary.py --days 365`, 951,920 synthetic events) | i9-12900H, load about 2 | 0.748 s median of 5 (0.734 to 0.760) |

A Pi 5 is expected to be several times slower; measure it (B6).

## Simulation-only measurement (not hardware)
Authoring machine, Python 3.12, one simulated day with four adapters at 60 s ticks (~1 s wall per
simulated day end-to-end including JSON Schema validation and SQLite writes). Not representative of a Pi.
