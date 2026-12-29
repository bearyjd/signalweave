# Feasibility matrix

Status values: **proven-sim** (works in simulation here), **hardware-dependent**, **experimental**, **unsupported**.
Nothing is *proven* on real hardware.

| Capability | Status | Evidence / blocker |
|---|---|---|
| Event schema, validation, migration, dedupe, replay | proven-sim | tests |
| Adapter isolation, heartbeats, gap detection | proven-sim | tests |
| Offline buffering with core acknowledgement | proven-sim | tests + container fault tests |
| TLS transport with per-node ACL | proven-sim (amd64 podman) | `compose_secure_smoke.sh` |
| Allowlist privacy policy, zone masks, identifier blocking | proven-sim | tests |
| Retention, export, deletion, hash-chained audit | proven-sim | tests |
| Local accounts, roles, dashboard | proven-sim | tests + headless browser |
| Arrivals, dwell, occupancy, heatmap | proven-sim | synthetic data; real accuracy unknown |
| Baseline anomalies | experimental | injected anomaly only; no seasonality |
| Person/vehicle/animal detection | hardware-dependent | runs on a Pi 5 with a webcam (detector alone: median 37 ms on one image); one person walking past counted once; accuracy and false counts unmeasured |
| Zone entry/exit/dwell tracking | experimental | video files and made-up tracks; crowded or occluded scenes untested |
| Vehicle colour | experimental | solid-colour tests only |
| Package detection | **unsupported** in practice | COCO has no parcel class (backpack/suitcase stand-in) |
| Aggregate spectrum, occupancy, waterfall | experimental | synthetic IQ; runs on a bladeRF on a Pi 5 (24 h, once a minute); levels uncalibrated and unvalidated; held sample blocks and `overflow` flags with the original radio stack, not seen in short checks with the matched one |
| bladeRF throughput on Pi 5 | hardware-dependent | B2: clean up to 20 MSPS requested, loses samples at 30; the 4x sample count seen then came from an old FPGA image (matched stack, 2026-12-21) |
| GPS via gpsd | hardware-dependent | fake server; a real receiver indoors reported for 24 h; never a fix |
| Clock discipline via chrony, PPS | hardware-dependent | not integrated |
| Enrolled household presence | experimental | fixture neighbour table; real phones sleep and may be missed |
| Home Assistant discovery | proven-sim | Home Assistant 2026.12.2 and 2026.12.3 over TLS, same host, synthetic events (`tests/homeassistant_smoke.py`) |
| Prometheus metrics; separate server and edge stacks | proven-sim | `compose_profiles_smoke.sh`, one host |
| Rain/dry arrival comparison | experimental | synthetic weather; no control for weekday or season |
| Lab synthetic experiments | proven-sim | toy models |
| Face/plate recognition research | not built | legal review first |
| Unknown-visitor identification or biometric profiles | **unsupported by policy** | |
| Production capture of IMSI/IMEI/MAC/BLE/TPMS identifiers | **unsupported by policy** | |
| arm64 | hardware-dependent | edge runs outside containers on a Pi 5; CI builds the image and runs it on a native arm64 runner; no image has run on a Pi |
| Docker, deployment across two hosts | experimental | CI runs the compose and plugin smoke tests with Docker on amd64; a Pi edge outside containers reached a workstation server over the LAN; two container projects only on one host (`tests/two_host/`) |
| Edge keeps events over restarts and a reboot | experimental | one Pi 5, reconciled by id: 10 service restarts, one `systemctl reboot`; no power pull or cable pull |
| Line counting with direction, count check | experimental | made-up tracks and data; no count by hand at a real camera |
| Camera view checks (frozen, blocked, moved) | experimental | no fault was provoked on a real camera |
| Unrecognized devices: when and how many (ADR-0048) | experimental | tests; not measured on a real network |
| Sweep and moving-node radio settings | experimental | one run each on a Pi 5 (`moving` from a simulated GPS); not tried against a known transmitter |
| Alerts to an address on the site, or by mail | experimental | a real Home Assistant with made-up events; no phone, no real mail server |
| Install and update without internet | experimental | real podman on amd64 in a closed network namespace; a bundle install on a Pi 5; no signature |
| Node version switch from the dashboard | experimental | one Pi 5, one run each way; no power cut |
| Server helper (start after reboot, update, backup) | experimental | podman and systemd in a container; no reboot of a real computer |
| PostgreSQL backend | experimental | tests and CI on amd64; not on a Pi |
