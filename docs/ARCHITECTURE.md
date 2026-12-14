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

### ADR-0010: The server pushes settings to nodes
Accepted (2026-12-12, by the project owner: "direct push"). An admin can change a node's settings from
the dashboard and they apply at once, with no approval step on the node.

**Mechanism.** The API writes a command to core's database; core signs it and publishes it to
`signalweave/v1/<node>/commands` (core may write, only that node may read, per the broker ACL). The node
checks the signature, applies the change, and answers with a `node.command` event. Core publishes again
every 30 s until it sees the answer or the command expires (1 h), so a node that is offline or restarting
still gets it, and the node ignores repeats by sequence number.

**Controls that stay**, because a hijacked admin login or a stolen broker password should not be able to
widen collection beyond what the node's owner set up on the node:
- Off by default: a node with no command key file accepts nothing. The key is made by
  `scripts/init_secrets.py`, one per node, and starting the node without it turns the feature off there.
- Commands carry an HMAC-SHA256 over the whole body (node, sequence, expiry, settings). The node refuses
  a wrong node, a bad signature, an expired command and any sequence number it has already seen.
- Only an admin can push; every push and every result is in the audit log.
- Closed vocabulary, validated on both sides, applied all or nothing: **enable or disable an adapter that is
  already in the node's config**, and **replace a camera's property zones**.
- Not pushable, only changed on the node: adding adapters or adapter types, device paths, URLs and other
  sources, camera privacy masks, `masked_zones`, the production/lab profile, retention, credentials. So a
  push can switch an adapter the owner provisioned on or off, but cannot add a new kind of collection, point
  it at a new source, or loosen a mask. Zone names that equal a masked zone are refused, and replacing a
  camera's zones always keeps the masked zones, first in the list, so a pushed zone cannot take over a masked
  area (the tracker gives a track to the first zone that holds it).
- Bounded: at most 5 unanswered commands per node (100 in all); the API answers 429 beyond that. Expiry is
  judged on the node's wall clock, and an expiry more than 25 h away is refused.
- The node keeps what it applied in `/data/remote.json` and restores it on restart. A disabled adapter is
  reported (`sensor.health` state `disabled`, repeated as a heartbeat), so it does not look like a failure.

**Cost of reversing.** Low for the code (delete the key files); the protocol is versioned (`v`).
**Residual risk.** Whoever holds an admin session can turn provisioned sensors on or off. The key per node
is shared with core, so a compromise of core can sign commands. A stolen node password can publish a false
"applied" answer for that node's own commands (it can already publish any event as that node). See T19.

### ADR-0011: Third-party adapters run in a confined process
Accepted (2026-12-12, by the project owner's standing instruction to continue the backlog). Status:
**experimental**: verified on one kernel (Linux 7.0, x86_64, Landlock ABI 8) with a test plugin, never with a
real third-party plugin or on a Pi. It also passes inside the project image under rootless podman on amd64 with the
compose hardening (read-only root, no capabilities, no-new-privileges, non-root): `tests/container_plugin_smoke.sh`.
A runtime whose default seccomp profile blocks the Landlock calls would make isolated plugins refuse to start
(fail closed), not run unconfined.

**Decision.** An adapter you did not write is configured as `type = "isolated"` with an `entry`. The
supervisor starts it in a child process (`python -m signalweave_sdk.child`) and talks to it in JSON lines over
a pipe. The built-in adapters stay in-process: they are reviewed with the project, and several need devices
and shared libraries that a sandbox would have to be told about one by one.

**What the child is allowed**, applied before any plugin code is imported (`signalweave_sdk/sandbox.py`):
- Files (Landlock): read the Python install, `sys.path`, the plugin's `read_paths`; read and write one private
  scratch directory, deleted when the process ends; open the `devices` listed (under `/dev`). Nothing else:
  not `/data`, not `/run/secrets`, not the spool.
- Network (seccomp): any socket that is not `AF_UNIX` fails; so do `ptrace`, `process_vm_*`, `bpf`,
  `perf_event_open` and `io_uring`. Landlock also denies TCP bind/connect and, on kernels with ABI 6, signals
  to processes outside the sandbox. Calls from a foreign ABI (x32, 32-bit) kill the process.
- Memory, open files and file size limits; no core files; an empty environment (no `SW_*` values, no keys);
  its own session; stdout redirected so that a stray `print` cannot corrupt the protocol.
- Fail closed: the child reports which layers took effect and the supervisor refuses a plugin when a layer in
  `require` (default: all three) is missing. A kernel without Landlock or seccomp means no isolated plugins.

**What the supervisor checks on every event** the plugin returns: the event schema, that `sensor_id` and
`node_id` are the ones it gave the plugin, that `event_type` was declared in the plugin's capabilities, and a
cap on events per reply. A violation fails the adapter (the event is never released). Events then pass the
same privacy filter as any adapter's, so identifiers are still stopped there.

**Never blocks.** `poll` sends a request, returns what has arrived, and a plugin that does not answer within
`poll_timeout_s` is killed. A dead plugin is restarted no sooner than `restart_after_s` (30 s). Failures reach
the normal degraded/failed handling with the exception type only, never text from the plugin.

**Not available on stock Raspberry Pi OS.** Measured on a Pi 5 (kernel 6.18.65+rpt, 2026-12-13): the kernel has no
Landlock (`CONFIG_SECURITY_LANDLOCK` is not set), so isolated plugins refuse to start there (fail closed). Seccomp is present. Options: a
kernel with Landlock (Ubuntu's Pi kernel probably has it; not checked), a custom Pi kernel, or confining plugins another
way (a container per plugin).

**What it does not give you.** It does not limit CPU use; it does not stop the plugin reading what the allow
list includes (a wide `read_paths` defeats it, and `/` is refused); it does not hide what the plugin senses
from the plugin; a device in `devices` is fully usable by it; and it cannot stop a plugin from emitting
plausible but false readings. Linux only. Reviewing a plugin's code is still the first control.

**Cost of reversing.** Low: the type is additive and nothing else depends on it.

### ADR-0013: Package hashes, image signing and pinned CI actions
**Status: proposed.** A recommendation only; none of it is implemented. No image has been published.

**Context.** Base and broker images are pinned by index digest and Python packages by version
(`constraints.txt`), so the same version number is trusted to mean the same file. Nothing lets a node check
that an image came from us. CI actions are referenced by tags, which their owners can move (T16).

**Recommendation.**
1. **Hashes.** One `requirements-<flavour>.txt` per image flavour (base: mqtt and api; vision: those plus
   vision), generated with `uv pip compile --universal --python-version 3.12 --generate-hashes` from the
   extras in `pyproject.toml`, so one file covers amd64 and arm64. The Dockerfile installs it with
   `pip install --require-hashes --only-binary=:all: -r ...`. A flavour build argument **replaces
   `EXTRAS`**, because hash checking refuses anything not listed. `constraints.txt` is then retired or
   generated from the same run.
2. **Signing**, from the first published image: sign the multi-architecture index by digest with a cosign
   **key pair whose private key is kept offline**, attach an SBOM as a signed attestation, check releases
   with `cosign verify --key`, and have nodes enforce it with a podman `policy.json` (`sigstoreSigned` with
   our public key). **Not keyless signing**: it depends on a public transparency log and an outside identity
   service, which conflicts with "no external network calls by default" and does not work on closed
   networks. cosign also uses a transparency log by default when signing with a key, so that must be
   switched off when signing and not required when verifying (the options differ between cosign versions).
3. **Actions** pinned by full commit id, with the tag in a comment. Dependabot is already configured for
   `github-actions`. The ids are to be looked up when the repository first has a remote; none are written
   now because they could not be checked offline.

**Costs.** Every dependency change means regenerating two files; whether Dependabot can do that for them has
not been checked. Arbitrary extra packages can no longer be added with a build argument. A release needs a
person with the offline key. There is no automatic revocation: a lost or leaked key means handing every node
a new public key. Before relying on it, check that the podman on the nodes can read the signatures the chosen
cosign version writes.

**What stays open (T16).** A hash or a signature says the file is the one we chose, not that it is safe; a
malicious release pinned at lock time passes. The signature says nothing about how the image was built. The
policy is checked when an image is pulled, so one built on the node or already there is not rechecked, and
whoever has root on a node can change the policy. Development and CI test installs, and the tools themselves
(`uv`, `pip-audit`, cosign), stay outside this.

**Alternatives.** Keyless signing (above); no signing, with nodes building from source (needs package index
access from every node, or a mirror).

**Cost of reversing.** Low for hashes and action pins. Higher for signing once nodes enforce a key.

### ADR-0016: Node instance numbers and duplicate node id detection
**Status: accepted.**

**Context.** Nothing stops two installs from running with one node id (a copied configuration, or a stolen
password). Simulator event ids come from the node id, sensor, seed and time, so two such edges make the same ids
and core silently keeps one copy. With real adapters the two streams merge under one name, and each edge's
heartbeats hide the other's death. On the TLS broker they also disconnect each other every few seconds.

**Decision.**
1. Each install has an **instance number**, a random integer from 1 to 2^31-1, made once and kept in a file
   beside the spool (`SW_INSTANCE_FILE`, default `<spool path>.instance`, mode 0600, written atomically). If it
   cannot be kept (unwritable, or a spool in memory with no `SW_INSTANCE_FILE`) the process reports a number of
   its own and logs a warning, but leaves it out of event ids. It numbers our own install; it is not a device
   identifier and is never sent as text.
2. Event ids that were derived from the node id alone also take the instance number: `sim-*` adapters get it as
   `id_salt`, and the supervisor's own ids include it. It survives restarts, so a restarted edge still re-creates
   its own ids and core still drops the repeats. With no kept number, ids are as before (so two edges that both
   lack one can still collide; their reports are still flagged).
3. `node.status` carries `instance` and `session_takeovers`.
4. Core **detects and flags, and refuses nothing**. Among a node's last 12 supervisor reports, in arrival order
   and received in the last 30 minutes, a *return* is a number showing up again after a different one. Two or
   more returns mean two installs are live: core records `node.conflict` (at most once per node per hour) and
   `/api/nodes` says `conflict: true` while the pattern lasts. One return can be a late retry, and a reinstall
   changes the number once, so neither is flagged.
5. The edge counts broker disconnects with reason 142 (session taken over). Three in five minutes are reported
   as a broker problem and in `session_takeovers`.

**Limits.** Detection needs both edges' reports to get through and takes about 15 minutes at the 5 minute report
period. Reports are judged by arrival, not timestamps, so deferred reports from before a reinstall that arrive
among the new ones can raise a false flag. Two edges that share the instance file (a cloned disk) look like one
install; only the takeover count shows them. Whoever holds a node's password can send any number, so the flag is
a warning to an operator, not a control. Isolated plugins and adapters other than `sim-*` choose their own ids.

**Alternatives.** Refusing the second install needs a rule for which one is real, and would let a thief lock out
the real node. A broker option cannot tell a second install from a reconnect. A hardware serial as the number
would be a stable device identifier, which we do not collect.

**Cost of reversing.** Low for detection. Removing the number from ids would make a restarted simulator's events
new to core once.
