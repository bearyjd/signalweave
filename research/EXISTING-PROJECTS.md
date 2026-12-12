# Existing projects survey

> **Verification status (checked 2026-12-10).** Licence and last-activity columns were checked against the
> upstream repository APIs and, where those gave no answer, the licence files. None of the listed
> repositories is archived on GitHub (the GitLab API did not report this for gpsd and chrony).
> "Last activity" means a push or project update, not a release, and does not by itself show healthy
> maintenance. ARM64 support,
> containers and stated requirements were checked separately on 2026-12-11: see
> [ARM64-AND-RESOURCES.md](ARM64-AND-RESOURCES.md). **Integration method and limitations are still
> unverified** and come from model knowledge. Library-level licences inside a repository can differ from the
> headline one. Not legal advice.

Recommendation key: **embed** (library in our process), **wrap** (we drive it as subprocess/API),
**separate** (deploy beside us, integrate over MQTT/HTTP), **avoid**.

| Project | Licence | Role / integration | Rec. | Key limitation / privacy note | Upstream | Licence checked | Last activity |
|---|---|---|---|---|---|---|---|
| libbladeRF | LGPL-2.1 (CLI GPL) | Device driver/API for bladeRF; link dynamically | embed (dynamic) | USB3 throughput on Pi untested; udev + firmware matching | https://github.com/Nuand/bladeRF | yes | 2026-10-02 |
| SoapySDR | BSL-1.0 | Vendor-neutral SDR API; lets RTL-SDR/bladeRF share an adapter | embed | Needs bladeRF Soapy module; abstraction hides some device features | https://github.com/pothosware/SoapySDR | yes | 2026-12-07 |
| GNU Radio | GPL-3.0 | DSP flowgraphs for heavy processing | separate/wrap | GPL: keep as separate process; Python/C++ overhead on Pi | https://github.com/gnuradio/gnuradio | yes | 2026-12-10 |
| SDRangel | GPL-3.0 | Interactive SDR app | avoid for production; useful for manual lab exploration | Demodulates comms; do not wire into production | https://github.com/f4exb/sdrangel | yes | 2026-12-10 |
| gpsd | BSD-2 | GPS daemon, JSON over socket | separate (use client) | PPS needs hardware support | https://gitlab.com/gpsd/gpsd | yes | 2026-12-10 |
| chrony | GPL-2.0 | Time sync using NTP/GPS/PPS | separate | Must be configured on host, not in container | https://gitlab.com/chrony/chrony | yes | 2026-12-09 |
| OpenCV | Apache-2.0 | Image processing, masks, motion | embed | Not a detector zoo; CPU cost | https://github.com/opencv/opencv | yes | 2026-12-10 |
| Frigate | MIT | NVR with object detection and MQTT events | **separate (strong candidate for Phase 2)** | Coral/Hailo support; its recordings are another data store needing retention/mask policy | https://github.com/blakeblackshear/frigate | yes | 2026-12-09 |
| FFmpeg | LGPL/GPL (build-dependent) | Decode RTSP/V4L2 | wrap (subprocess) | Build flags change licence | https://github.com/FFmpeg/FFmpeg | yes | 2026-12-10 |
| GStreamer | LGPL-2.1 | Pipeline-based media | wrap/embed | Plugin sprawl | https://github.com/GStreamer/gstreamer | yes | 2026-12-10 |
| ONNX Runtime | MIT | Model inference, CPU/ARM64 | embed | Pick models with permissive licences | https://github.com/microsoft/onnxruntime | yes | 2026-12-10 |
| TensorFlow Lite / LiteRT | Apache-2.0 | Edge inference, Coral | optional | Ecosystem churn/renaming | https://github.com/google-ai-edge/LiteRT | yes | 2026-12-10 |
| Ultralytics YOLO | AGPL-3.0 (commercial alt.) | Popular detectors | avoid/isolate | AGPL implications; check model weights licence | https://github.com/ultralytics/ultralytics | yes | 2026-12-10 |
| BlueZ | GPL-2.0 (lib LGPL) | BLE stack | separate | Scanning exposes addresses: aggregate/enrolled only | https://github.com/bluez/bluez | yes | 2026-12-10 |
| Linux wireless (nl80211, iw) | GPL / ISC | Wi-Fi interfaces | separate | Monitor mode support depends on adapter | - | no | not checked |
| Home Assistant | Apache-2.0 | Home automation hub | separate; integrate over MQTT discovery | Don't rebuild generic dashboards | https://github.com/home-assistant/core | yes | 2026-12-10 |
| Mosquitto | EPL-2.0 OR BSD-3-Clause (EDL-1.0) | MQTT broker | separate | Configure TLS/ACLs | https://github.com/eclipse-mosquitto/mosquitto | yes | 2026-12-10 |
| Node-RED | Apache-2.0 | Flow wiring | optional | Another attack surface | https://github.com/node-red/node-red | yes | 2026-12-08 |
| PostgreSQL | PostgreSQL | Relational store | separate | Operational overhead on Pi | https://github.com/postgres/postgres | yes | 2026-12-10 |
| TimescaleDB | Apache-2.0 outside `tsl/`, Timescale License inside | Time-series extension | defer (ADR-0003) | TSL features not OSS; verify which features we'd need | https://github.com/timescale/timescaledb | yes | 2026-12-10 |
| SQLite | Public domain | Spool + MVP store | embed | Single-writer; fine for one property | https://sqlite.org | yes (copyright page) | not checked |
| FastAPI | MIT | API | embed |  | https://github.com/fastapi/fastapi | yes | 2026-12-10 |
| React / TypeScript | MIT / Apache-2.0 | UI | embed |  | https://github.com/react/react https://github.com/microsoft/TypeScript | yes | 2026-12-10, 2026-12-10 |
| Plotly | MIT | Charts | embed |  | https://github.com/plotly/plotly.js | yes | 2026-12-10 |
| Grafana | AGPL-3.0 | Ops dashboards | separate (optional) | AGPL: separate process only | https://github.com/grafana/grafana | yes | 2026-12-10 |
| Prometheus | Apache-2.0 | Metrics | separate |  | https://github.com/prometheus/prometheus | yes | 2026-12-10 |
| OpenTelemetry | Apache-2.0 | Traces/metrics/logs | embed (opt-in) | Exporters must default to local | https://github.com/open-telemetry/opentelemetry-python | yes | 2026-12-10 |
| paho-mqtt | EPL-2.0 OR BSD-3-Clause (EDL-1.0) | MQTT client | embed | Check AGPL compatibility in the licence audit | https://github.com/eclipse-paho/paho.mqtt.python | yes | 2026-11-04 |

## Compatibility notes to confirm
Apache-2.0 and MIT code can generally be combined into AGPL-3.0 works. GPL-3.0 tools stay separate
processes. EPL-2.0 needs the Secondary License clause check. All unverified, and not legal advice.
