<p align="center"><img src="docs/assets/banner.svg" alt="SignalWeave: local-first sensing for your own property" width="100%"></p>

# SignalWeave

**[North Star v1.4](docs/NORTH-STAR.md)** governs product priorities and acceptance.

**Offline-first correlation and visualization to find patterns in people and selectors.**

SignalWeave serves two analyst styles: **macro** review to find patterns and extract
meaning over time and space, and **tactical** review to answer a narrow question such as
**“Was I followed today?”**. The host stitches accepted observations into inspectable
**“seen again”** patterns across time, distance and direction — including different GPS
coordinates — and can report a bounded, inspectable same-person or same-vehicle association
probability with evidence and uncertainty ([North Star §7](docs/NORTH-STAR.md#same-person-association-experimental),
[ADR-0058](docs/ARCHITECTURE.md#adr-0058)), without claiming identity or building a
persistent identity graph.

[Run the M0–M6 software checks](docs/TACTICAL-ACCEPTANCE.md) to exercise the platform without a device.

[Try Tactical offline](docs/JOURNEY-REPLAY.md#interactive-tactical-rehearsal) with
`.venv/bin/python scripts/journey_demo.py --tactical /tmp/Tactical.html`.
Open the file in a browser and use **Next step** to reconnect, or **Reset** to rehearse from departure.

[Replay a synthetic journey](docs/JOURNEY-REPLAY.md) with
`.venv/bin/python scripts/journey_demo.py`. Unwanted accompaniment review is experimental.
The optional [private journey journal](docs/PRIVATE-JOURNEYS.md) supports owner marks and offline report imports.
[Run the synthetic Multi-INT fusion pipeline](docs/MULTI-INT-FUSION.md) with
`.venv/bin/python scripts/multi_int_fusion.py --out /tmp/signalweave-fusion` for lab and
production reviews of “seen again” observations, coverage gaps and uncertainty.
Live deployments still use the existing residential and sensor workflows.

Repository: https://github.com/bearyjd/signalweave (CI runs there; no hosted deployment). You can run it from
[your own git host](docs/HOSTING.md).

A local-first, self-hosted platform for property activity observation, environmental sensing,
longitudinal analytics and controlled RF privacy research. Licence: AGPL-3.0-or-later
([LICENSE](LICENSE), [ADR-0006](docs/ARCHITECTURE.md)).

[Correlation and visualization](docs/CORRELATION-BOUNDARY.md) work from validated events as an
independent layer hosted on GitHub. Its analysis work is developed and tested on synthetic
data, so censored models can work here without hardware or raw captures. Optional plugins
are raw data feeds in a
[separate repository](https://git.grepon.cc/barbed2369/signalweave-plugin-mobile-bt-tpms) with its own release cycle;
the heavy lifting lives there and is handled by uncensored models.

## How it fits together

```mermaid
flowchart LR
  subgraph node["📡 Node (Raspberry Pi)"]
    S["Radio (receive-only)<br>Camera<br>GPS<br>Your own devices"] --> E["Edge: privacy filter<br>and offline spool"]
  end
  subgraph server["🏠 Server (your computer)"]
    B["MQTT broker"] --> C["Core: checks and stores"]
    C --> D["API and dashboard"]
  end
  E -- "MQTT over TLS" --> B
  B -. "signed settings, if turned on" .-> E
  D --> U["🖥️ Your browser"]
  C -. "alerts, if set up" .-> A["🔔 An address or mail server<br>on your network"]
```

## Honest status

**Hardware support remains experimental.** The [measurement log](research/HARDWARE-BENCHMARKS.md)
covers one Raspberry Pi 5, one receive-only bladeRF 2.0 micro, a USB webcam and local gpsd.
The matched radio stack removed the observed sample repetition in short checks. A cold boot and
calibrated reference are still outstanding. See [Pi operations](docs/PI-OPERATIONS.md) for local
checks, trials and offline recovery.

| Area | State |
|---|---|
| Event pipeline: schema, adapters, offline spool, acknowledgements, store, retention, audit | Tested, including container fault tests |
| Privacy: allowlist policy, masks, identifier blocking, consented presence | Tested |
| API with local accounts and roles; web dashboard | Tested; checked in a headless browser |
| Analytics: arrivals, dwell, occupancy, heatmap, anomalies, hour-of-week and rain-stratified baselines | Tested on synthetic data only |
| Correlation and visualization: patterns in people and selectors, macro and tactical analyst views | Timeline, private journey review, identifier event contract and synthetic [Multi-INT fusion](docs/MULTI-INT-FUSION.md) “seen again” review exist; run `.venv/bin/python scripts/multi_int_fusion.py --demo` for synthetic Patterns and Tactical dashboards with **experimental** bounded associations |
| TLS deployment with per-node MQTT permissions | Tested on one amd64 host with rootless podman |
| Camera detection (YOLOX-nano), zones, tracking | Video files, one sample image, one USB webcam (**one person counted live, one trial**) |
| SDR aggregate spectrum | **Experimental** on one xA9. The original mismatched stack produced held blocks and overflow flags. [Matched measurements](research/overnight/20261221-radio-comparison/README.md) |
| GPS through `gpsd` | **Hardware-dependent**. Local gpsd reported no fix. Reference accuracy is unmeasured. |
| Home Assistant discovery, Prometheus, separate server and edge stacks | Tested on one host with synthetic data |
| Raspberry Pi 5 | A node with a real radio, webcam and GPS receiver (indoors, no fix) ran 24 h, and over a 72 h span that was not one unbroken run; events of those runs were not reconciled one by one, and camera accuracy was not measured. Later, one 24 h window, ten restarts and a reboot were reconciled event by event, none lost. **Experimental** |
| Alerts to an address or by mail on your network | **Experimental** ([Alerts](docs/ALERTS.md)) |
| Anti-stalking tools: radio sweep, moving or standing, unrecognized devices over time, timeline, handover bundle | **Experimental**; the sweep was never tried with a tracker, movement not on the road ([what it does and does not](docs/ANTI-STALKING.md)) |
| Second step at sign-in, accounts, backup and update from the dashboard | **Experimental** ([Operator handbook](docs/OPERATOR-HANDBOOK.md)) |
| CI on GitHub: lint, tests, Docker stack smoke tests, amd64 and arm64 (QEMU) image builds, and the compose smoke tests on a native arm64 runner | Runs on GitHub for each change and passed on main on 2026-12-29, the arm64 job included. No arm64 image has run on a Pi |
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

## Install it
[Install SignalWeave](docs/INSTALL.md): a server on a Linux computer and a node on a Raspberry Pi, step by step, first with
simulated sensors. It also covers updates, backups, troubleshooting and removal.

## Documentation
**[Install](docs/INSTALL.md)** · [Your own git host](docs/HOSTING.md) · [Alerts to a phone](docs/ALERTS.md) · [Architecture](docs/ARCHITECTURE.md) · [Multi-INT fusion](docs/MULTI-INT-FUSION.md) · [Deployment](docs/DEPLOYMENT.md) · [Operator handbook](docs/OPERATOR-HANDBOOK.md) · [Hardware](docs/HARDWARE.md) ·
[Event schema](docs/EVENT-SCHEMA.md) · [Plugin SDK](docs/PLUGIN-SDK.md) · [Privacy](docs/PRIVACY.md) ·
[Threat model](docs/THREAT-MODEL.md) · [Anti-stalking tool suite](docs/ANTI-STALKING.md) · [Roadmap](ROADMAP.md) · [Backlog](BACKLOG.md) ·
[Releasing](docs/RELEASING.md) ·
[Existing projects](research/EXISTING-PROJECTS.md) · [ARM64 and resources](research/ARM64-AND-RESOURCES.md) ·
[Licences](research/LICENCES.md) · [Feasibility](research/FEASIBILITY-MATRIX.md) ·
[Benchmarks](research/HARDWARE-BENCHMARKS.md) · [Lab results](research/lab/RESULTS.md)

## Non-negotiables
1. Capture is receive-only. The separate authorized mode in ADR-0052 is unavailable. No communication payloads; no subscriber or equipment identifiers in production.
2. No persistent identities for unknown people, vehicles or devices; no identity graphs. Bounded, inspectable selector-to-person or selector-to-vehicle association probabilities within a review window are allowed ([North Star §7](docs/NORTH-STAR.md#same-person-association-experimental), [ADR-0058](docs/ARCHITECTURE.md#adr-0058)).
3. Local-first: no telemetry or cloud upload.
4. Lab research uses synthetic fixtures and enrolled, consenting participants only.
5. No hardware claim without a recorded measurement.
