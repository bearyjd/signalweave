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
| Person/vehicle/animal detection | hardware-dependent | model runs on a sample image; Pi speed and scene accuracy unknown |
| Zone entry/exit/dwell tracking | experimental | video files; crowded or occluded scenes untested |
| Vehicle colour | experimental | solid-colour tests only |
| Package detection | **unsupported** in practice | COCO has no parcel class (backpack/suitcase stand-in) |
| Aggregate spectrum, occupancy, waterfall | hardware-dependent | synthetic IQ; no radio |
| bladeRF throughput on Pi 5 | hardware-dependent | benchmark needed |
| GPS via gpsd | hardware-dependent | fake server |
| Clock discipline via chrony, PPS | hardware-dependent | not integrated |
| Enrolled household presence | experimental | fixture neighbour table; real phones sleep and may be missed |
| Home Assistant discovery | proven-sim | Home Assistant 2026.12.2 over TLS, same host, synthetic events |
| Prometheus metrics; separate server and edge stacks | proven-sim | `compose_profiles_smoke.sh`, one host |
| Rain/dry arrival comparison | experimental | synthetic weather; no control for weekday or season |
| Lab synthetic experiments | proven-sim | toy models |
| Face/plate recognition research | not built | legal review first |
| Unknown-visitor identification or biometric profiles | **unsupported by policy** | |
| Production capture of IMSI/IMEI/MAC/BLE/TPMS identifiers | **unsupported by policy** | |
| arm64 | unverified | wheels and base images exist; never run |
| Docker, deployment across two hosts | unverified | |
