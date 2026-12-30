# Synthetic Multi-INT fusion

The main repository proves its correlation and visualization layer on **accepted synthetic
events only**. No plugin checkout, live receiver, hardware, raw capture, credentials or
external network are needed. The pipeline runs scripted synthetic sources through the real
`EdgeNode -> PrivacyFilter -> Spool -> MemoryTransport -> CoreService` path, then builds
inspectable **“seen again”** observations over time, distance and direction for macro and
tactical review.

## Run it

From the checkout with the project dependencies installed, write to a new folder:

```sh
.venv/bin/python scripts/multi_int_fusion.py --out /tmp/signalweave-fusion
.venv/bin/python scripts/multi_int_fusion.py --verify /tmp/signalweave-fusion
```

Open `/tmp/signalweave-fusion/production/review.html` or `lab/review.html` locally.
Omitting `--out` prints `summary.json` to standard output. `--verify` checks the SHA-256
manifest and refuses any raw identifier in a production artifact.

The scenario has a fixed UTC clock (08:00–09:20 on 30 December 2026), deterministic event
ids and `provenance.synthetic = true` on every accepted event. It includes:

- `home-01`: fixed GPS, a camera with a vehicle entry/exit, a gate contact, enrolled phone
  presence, an enrolled keyfob withdrawn during the window, an unrecognized-device count,
  and receive-only RF band-power and sweep summaries.
- `mobile-01`: distinct GPS coordinates along a route, a scripted `no_fix` GPS gap from
  08:18 to 08:42, coarse appearance episodes (including two visits in the same zone 60 s
  apart), a copied camera report with a different event id, and plugin-shaped
  `wireless.identifier_observed` events for Wi-Fi MAC, Bluetooth MAC, BLE MAC, IMSI, IMEI
  and TPMS id.
- `terrace-01`: a camera and weather context with no GPS adapter, for observations whose
  location is missing.

## Artifacts

```text
lab/events.jsonl          accepted events, identifiers kept
lab/fusion.json           full correlation read model
lab/review.html           self-contained review page
production/events.jsonl   accepted events, identifiers dropped
production/fusion.json    production correlation read model
production/review.html    production review page
summary.json              profile counts, verification flags and provenance
MANIFEST.sha256           checksums of the seven files above
```

The lab profile keeps the 8 synthetic identifier events through the edge and spool. The
production profile drops them in `PrivacyFilter` before spooling with a hashed
`audit.privacy_drop` event for each dropped event (`reason = identifier_blocked`). No raw
identifier value may appear in production spool payloads, transport messages, core events,
logs, review files or `summary.json`. Tests and script verification assert each of these,
including that the production review has no selector patterns.

## Correlation read model

`signalweave_analytics.fusion` (also exported from `signalweave_analytics`) is pure and
works over accepted event dicts:

```python
from signalweave_analytics import correlate

read_model = correlate(events)
```

`correlate()` returns JSON-serializable data with:

- **Provenance and window**: synthetic/real event counts and the accepted time window.
- **Patterns**: inspectable “seen again” observations. Appearance, enrolled-reference and
  lab-selector patterns stay separate. Each pattern has a claim, limitations, observation
  count, source lineage per observation, and links between consecutive observations with
  elapsed seconds, straight-line distance, bearing/compass direction and an ambiguity flag.
- **Coverage**: per-node valid fixes, `no_fix`/`missing_fix` gaps, state changes and
  covered node-hours. A gap is longer than 90 s between valid fixes; `no_fix` events inside
  it distinguish a reported lack of fix from an absent stream.
- **Context**: weather, contacts, latest RF band rows and vehicle entries.
- **Macro summary**: counts by type, node and pattern kind, person episodes, selector
  observations, covered node-hours and rates per covered hour, coverage gaps and changes.
- **Tactical review**: the question “Was I followed today?”, findings with cited event ids,
  GPS gaps, uncertainty, ordinary alternative explanations and limits.

Copies of one report (same type, time, node, sensor, zone and metadata) are deduplicated
even when they carry different event ids, so they cannot corroborate each other. Enrolled
withdrawal clears that reference's linked history. Ambiguous appearances (same node and
zone within 60 s) are flagged as possibly one visit. Missing location or direction is
reported plainly rather than filled in. Distances are great-circle separation between the
nearest recorded GPS fixes, not a route or anyone else's location.

The model never presents an appearance or selector match as proof of identity and never
gives an all-clear when observations or coverage are missing. The bounded, experimental
same-person or same-vehicle association probability engine ([North Star §7](NORTH-STAR.md#same-person-association-experimental),
[ADR-0058](ARCHITECTURE.md#adr-0058)) may link accepted selector observations with
person or vehicle observations within a review window, with source lineage, evidence,
uncertainty and alternative explanations, but without a persistent ID or identity graph.
The fusion read model does not yet compute that association. Production profiles retain
no raw identifiers, so selector recurrence or association there requires an approved
minimized projection.

## What the synthetic review shows

The frozen scenario is expected to produce:

- Lab: 274 stored events including 8 synthetic identifier events; selector patterns for
  the repeated `wifi_mac` and `tpms_id`, two appearance patterns and one enrolled pattern.
- Production: 274 stored events with 8 `audit.privacy_drop` events instead of identifiers;
  the same appearance and enrolled patterns and no selector pattern.
- One `mobile-01` GPS gap (24 minutes, `no_fix`), an ambiguous pair of plaza appearances,
  and a terrace appearance pattern whose links have no location or direction.
- A tactical review that cites recurring observations and the GPS gap, reports uncertainty
  and alternative explanations, and says this cannot establish that anyone followed you.

## Tests and CI

```sh
.venv/bin/python -m pytest -q tests/test_multi_int_fusion.py
.venv/bin/python scripts/check_hashes.py
```

The tests cover both profiles through the real edge/spool/core path, identifier removal
before spool and from logs/transport/artifacts, analytics lineage and deduplication,
ambiguous links, GPS gaps, missing location/direction, withdrawal, insufficient evidence,
deterministic checksummed artifacts and the workflow pins.

[`.github/workflows/multi-int-fusion.yml`](../.github/workflows/multi-int-fusion.yml) runs
the focused tests, generates `fusion-artifacts`, verifies it and uploads it. Actions are
pinned by full commit id. Checkout, `uv` setup and artifact upload are the only network
steps; the pipeline itself is offline. The workflow needs no secrets, hardware or plugin
checkout, and keeps `contents: read`.

Experimental: this validates host correlation and privacy behavior on synthetic fixtures,
not hardware, real captures or field accuracy. See [North Star v1.4](NORTH-STAR.md),
[the ownership boundary](CORRELATION-BOUNDARY.md) and
[ADR-0055/ADR-0056/ADR-0057](ARCHITECTURE.md#adr-0055).
