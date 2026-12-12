# Architecture

Capability labels: **proven** (measured here), **hardware-dependent** (needs real hardware),
**experimental**, **unsupported**. Nothing is proven on physical sensor hardware.

## Context

```mermaid
flowchart LR
  subgraph Pi["Edge node"]
    A[adapters: gpsd, camera,<br/>spectrum, presence, sims] --> SUP[supervisor<br/>isolation + heartbeat]
    SUP --> PF[privacy filter<br/>allowlist, masks]
    PF --> SP[(SQLite spool)]
  end
  SP -- "events (MQTT v5, TLS, QoS 1)" --> B[(Mosquitto<br/>per-node ACL)]
  B --> CORE[core: validate, policy,<br/>dedupe, store, retention]
  CORE -- "ack per event" --> B
  B -. ack .-> SP
  CORE --> DB[(SQLite)]
  DB --> API[api: accounts, roles,<br/>analytics, audit]
  API --> UI[local dashboard]
  CORE -. aggregate states .-> HA[Home Assistant]
  LAB[lab container<br/>no network, synthetic data]
```

## Delivery sequence

```mermaid
sequenceDiagram
  participant E as Edge spool
  participant B as Broker
  participant C as Core
  E->>B: event (QoS 1)
  B->>C: event
  C->>C: validate, policy, INSERT OR IGNORE, commit
  C->>B: ack {event_id, outcome}
  B->>E: ack
  E->>E: mark done
  Note over E: no ack within 30 s: publish again (core dedupes)
```

## Components

| Directory | Contents | State |
|---|---|---|
| `apps/edge` | Config, supervisor, privacy filter, spool, MQTT transport | proven in simulation + containers |
| `apps/core` | Ingest, store, retention sweep, hash-chained audit, rate limit, Home Assistant states | proven in simulation + containers; HA checked once |
| `apps/api` | Local accounts, roles, queries, export/delete, metrics, dashboard | tested; headless-browser checked |
| `apps/lab` | Consent store, synthetic fixtures, experiments | tested |
| `adapters/gps` | sim, `gpsd` | gpsd tested against a fake server |
| `adapters/sdr` | sim, `spectrum` (SoapySDR/file/synthetic) | DSP tested on synthetic IQ; SoapySDR untried |
| `adapters/vision` | sim, `camera` (masks, detector, tracker, zones) | tested on video files; no camera |
| `adapters/environment` | sim weather, enrolled `presence` | tested on a fixture neighbour table |
| `packages/*` | Event schema and privacy policy, adapter SDK, analytics | tested |

## Data stages

`raw -> normalized -> derived -> aggregate -> audit`, carried in each event's `stage`. IQ samples
and camera frames are never events: they stay inside the adapter that read them (one masked
preview frame may be written, if enabled).

## Architectural decision records

### ADR-0001: Python for the MVP
Accepted. Revisit hot paths (IQ, inference) only if hardware benchmarks require it.

### ADR-0002: MQTT v5 transport, SQLite spool, application-level acknowledgement
Accepted. A broker acknowledgement is not proof of storage: with broker queueing alone, restarting
core lost 41 of 90 events in testing. The edge therefore keeps each event until **core** confirms
it, and re-publishes every 30 s. Delivery is at-least-once; core dedupes on `event_id`.
`tests/compose_smoke.sh` shows nothing lost across core restart, edge network outage, broker
restart and broker SIGKILL (one host). Remaining limits: the spool evicts the oldest rows past
100 000 (counted in `Spool.evicted`); a rejected event is acknowledged and dropped (audited), except one
timestamped too far ahead, which is left unacknowledged for a later retry.
A dead link is noticed by the 15 s keepalive; meanwhile one publish stays outstanding so sensor
polling is not slowed. Full-bandwidth IQ is never published.

### ADR-0003: SQLite first
Accepted. Enough for one property. Move to PostgreSQL (partitioned) when concurrent writers or
long-range queries need it. TimescaleDB is split-licensed; not needed yet.

### ADR-0004: Privacy enforced in code, fail closed
Accepted. A shared policy (`signalweave_events/privacy.py`) admits only registered event types and
metadata keys, and rejects forbidden keys and identifier-shaped values. It runs at the edge and
again in core. Audit records hold reasons and field paths, never rejected values.

### ADR-0005: Wrap mature projects
Accepted: ONNX Runtime + OpenCV for vision (Frigate remains an alternative to evaluate), SoapySDR
for radios, gpsd + chrony for time, Mosquitto for transport.

### ADR-0006: Licence
**Accepted** (2026-12-12, by the project owner): AGPL-3.0-or-later; the full text is in `LICENSE`. Python dependencies in use are MIT/BSD/Apache or EPL-2.0 OR
BSD-3-Clause. The detector model fetched by `scripts/fetch_model.py` is from an Apache-2.0
repository. System components (SoapySDR modules, libbladeRF, gpsd) still need review; see
research/LICENCES.md. Not legal advice. The choice is costly to reverse once others contribute, because
relicensing needs every contributor's consent; keep contributions under the same licence.

### ADR-0007: Lab is separate
Accepted. The lab container has no network and its own volume, and holds synthetic data and consent
records. Production code imports nothing from it.

### ADR-0008: Dependency-free dashboard
Accepted for the MVP (the brief suggested React/TypeScript). Static HTML/CSS/JS served by the API:
no build chain, no CDN, strict CSP. Revisit if the UI grows (zone editor, plugin management).

### ADR-0009: Heartbeats distinguish quiet from blind
Accepted. Healthy adapters emit `sensor.health: ok` every 5 min. Gaps mark days incomplete so a
power cut is not reported as an unusually quiet day.

## Open questions
- Zone polygons are in image space; world-space mapping would be needed for speed or distance.
- Clock reconciliation across nodes with `timestamp_uncertainty_ms`.
- Whether to move detection to a server and ship frames over the LAN (privacy cost) or keep it on the Pi.
