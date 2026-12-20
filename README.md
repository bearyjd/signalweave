# SignalWeave

**Multimodal sensing, sensor fusion, and temporal pattern analysis.**

Repository: https://github.com/bearyjd/signalweave (CI runs there; no hosted deployment).

A local-first, self-hosted platform for property activity observation, environmental sensing,
longitudinal analytics and controlled RF privacy research. Licence: AGPL-3.0-or-later
([LICENSE](LICENSE), [ADR-0006](docs/ARCHITECTURE.md)).

## Honest status

**Very little has met hardware, and nothing is `proven` on it.** One Raspberry Pi 5 with one bladeRF 2.0 micro has
been used, receive-only: several benchmarks (one partly failed; [results](research/HARDWARE-BENCHMARKS.md)) and a
few runs of the SDR adapter, including one 30-minute end-to-end run. One USB webcam has been used briefly, counting one person walking past once (one trial); no GPS receiver has been used. Everything below was otherwise tested with
simulated data, video files, synthetic samples or fake servers.

| Area | State |
|---|---|
| Event pipeline: schema, adapters, offline spool, acknowledgements, store, retention, audit | Tested, including container fault tests |
| Privacy: allowlist policy, masks, identifier blocking, consented presence | Tested |
| API with local accounts and roles; web dashboard | Tested; checked in a headless browser |
| Analytics: arrivals, dwell, occupancy, heatmap, anomalies, hour-of-week and rain-stratified baselines | Tested on synthetic data only |
| TLS deployment with per-node MQTT permissions | Tested on one amd64 host with rootless podman |
| Camera detection (YOLOX-nano), zones, tracking | Video files, one sample image, one USB webcam (**one person counted live, one trial**) |
| SDR aggregate spectrum | Synthetic samples; **experimental** on one bladeRF (padded sample blocks; measurements flagged `overflow`; the 5 MSPS read stall was not seen in 120 trials once the stream is closed before each retune) |
| GPS through `gpsd` | Fake server; **no receiver** |
| Home Assistant discovery, Prometheus, separate server and edge stacks | Tested once on one host with synthetic data |
| Raspberry Pi 5 | A simulated edge (not in a container) delivered to a server over the LAN, through broker stops and an edge kill |
| CI on GitHub: lint, tests, Docker stack smoke tests, amd64 and arm64 (QEMU) image builds | Passed once on 2026-12-16; nothing run from the arm64 image |
| Container stacks across two physical hosts, Docker on a real host of your own | **Untried** |
| Face and plate recognition research | **Not built**, awaiting legal review |

## Try it without hardware

```bash
uv venv .venv && uv pip install -p .venv/bin/python -e ".[mqtt,api,vision,dev]"
.venv/bin/python -m pytest tests

export PYTHONPATH=$(.venv/bin/python -c "import tomllib;print(':'.join(tomllib.load(open('pyproject.toml','rb'))['tool']['pytest']['ini_options']['pythonpath']))")
.venv/bin/python -m signalweave_sim --days 30 --db demo.db
printf 'choose-a-long-password\n' | .venv/bin/python -m signalweave_api.users add me --role admin --db demo-auth.db
SW_DB_PATH=demo.db SW_AUTH_DB=demo-auth.db SW_COOKIE_INSECURE=1 .venv/bin/python -m signalweave_api.main
# http://localhost:8080  (the data ends when you ran the simulator, so sensors turn "silent" 15 minutes later)
```

Containers: see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) (read the AppArmor note on Ubuntu).

## Documentation
[Architecture](docs/ARCHITECTURE.md) · [Deployment](docs/DEPLOYMENT.md) · [Operator handbook](docs/OPERATOR-HANDBOOK.md) · [Hardware](docs/HARDWARE.md) ·
[Event schema](docs/EVENT-SCHEMA.md) · [Plugin SDK](docs/PLUGIN-SDK.md) · [Privacy](docs/PRIVACY.md) ·
[Threat model](docs/THREAT-MODEL.md) · [Roadmap](ROADMAP.md) · [Backlog](BACKLOG.md) ·
[Releasing](docs/RELEASING.md) ·
[Existing projects](research/EXISTING-PROJECTS.md) · [ARM64 and resources](research/ARM64-AND-RESOURCES.md) ·
[Licences](research/LICENCES.md) · [Feasibility](research/FEASIBILITY-MATRIX.md) ·
[Benchmarks](research/HARDWARE-BENCHMARKS.md) · [Lab results](research/lab/RESULTS.md)

## Non-negotiables
1. Receive-only RF. No communication payloads; no subscriber or equipment identifiers in production.
2. No persistent identities for unknown people, vehicles or devices; no identity graphs.
3. Local-first: no telemetry or cloud upload.
4. Lab research uses synthetic fixtures and enrolled, consenting participants only.
5. No hardware claim without a recorded measurement.
