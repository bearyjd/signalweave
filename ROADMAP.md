# Roadmap

See the [Pi deployment and reliability plan](docs/PI-OPERATIONS-PLAN.md) for the current rollout and acceptance checks.

## Smallest useful MVP
One Pi (or any Linux box) with a **real webcam**, the core, API and dashboard: daily arrivals and
dwell with sensor health. The software exists; it has not met a camera.

| Phase | Done in software | Needs hardware or a decision |
|---|---|---|
| 0 Research | Architecture, ADRs, threat model, PIA, survey (licences/activity checked) | ARM64 and resource verification; legal review |
| 1 Edge foundations | Supervisor, spool, acknowledgements, gpsd adapter, config, TLS, offline backup and recovery | Real GPS, device discovery, udev rules, Pi 5 run |
| 2 Property observation | Camera pipeline, masks, zones, tracking, storage, dashboard, event history and export | Camera, detector accuracy on your scene, zone setup |
| 3 RF awareness | Aggregate spectrum, waterfall | bladeRF + SoapySDR, throughput benchmarks, calibration |
| 4 Analytics | Baselines, occupancy, anomalies, completeness, weekly totals, rain/dry comparison | Weeks of real data; seasonality |
| 5 Controlled research | Consent store, synthetic experiments, isolated container | Authorised test devices; legal review before biometrics |
| 6 Distributed | Per-node credentials, multi-node attribution, server/edge profiles | Two-host test, acceleration, config management |

## Exit criteria for "proven"
A dated entry in research/HARDWARE-BENCHMARKS.md (device, firmware, OS, method, result).
