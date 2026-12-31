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

Both synthetic JSONL exports omit the optional `sensor.health` field `poll_ms`.
It measures execution time on the runner and varies with load. The core keeps the
original measurement and the exports retain sensor states and errors.

The scenario has a fixed UTC clock (08:00–09:20 on 30 December 2026), deterministic event
ids and `provenance.synthetic = true` on every accepted event. It includes:

- `home-01`: fixed GPS, a camera with two vehicle arrivals, a departure and matching synthetic TPMS observations, a gate contact, enrolled phone
  presence, an enrolled keyfob withdrawn during the window, an unrecognized-device count,
  and receive-only RF band-power and sweep summaries.
- `mobile-01`: distinct GPS coordinates along a route, a scripted `no_fix` GPS gap from
  08:18 to 08:42, coarse appearance episodes (including two visits in the same zone 60 s
  apart), a copied camera report with a different event id, and plugin-shaped
  `wireless.identifier_observed` events for Wi-Fi MAC, Bluetooth MAC, BLE MAC, IMSI, IMEI, SUCI, GUTI and TMSI.
- `terrace-01`: a camera and weather context with no GPS adapter, for observations whose
  location is missing.

## Interactive review

With the API dependencies installed, run `.venv/bin/python scripts/multi_int_fusion.py --demo`.
The command starts a temporary lab on loopback port 8097 and prints the sign-in details
and UTC date for Tactical. Stop it with Ctrl+C to remove the temporary database. It
replays three days at different sites, with wireless fixtures only on the newest day.

The admin dashboard has two synthetic-only views. Neither reads the private journey
journal. They use stored, unexpired observations, require a signed-in admin session,
and exclude production selectors even when a lab database is reopened in production.

- **Patterns** compares a date range with the preceding equal duration. Group by
  calendar day, Monday-based week or node. Choose an observation category or enter
  a node name. Group counts are recomputed within each group, so their sum can
  differ from the whole-window recurrence count. Rates use GPS-covered node-hours,
  which measure location availability and do not establish camera uptime.
- **Tactical** shows a selected day or a rolling 1, 6 or 24 hours. Open the evidence
  timeline for UTC timestamps and source references. Compare the preceding week
  ending on the selected day, or return from Patterns to its last selected day.
- The GET routes `/api/fusion/macro`, `/api/fusion/macro/export` and
  `/api/fusion/tactical` accept `day` or an inclusive `since` and exclusive `until`,
  plus optional `tz` and `node`. Macro accepts `group=day|week|node` and
  `category=all|appearance|selector|enrolled`. Export returns aggregate rows and
  filters as `fmt=csv|json`. A window allows 5,000 eligible events and up to 31 days
  for Patterns or one day for Tactical, with an hour of daylight-saving allowance.
  Narrow a selection after HTTP 413. Retry after a concurrent deletion (HTTP 409).

### Contract compatibility

The v1.0 synthetic scenarios cover these registered `wireless.identifier_observed` inputs.

| Kind | Required value | Lab | Production |
| --- | --- | --- | --- |
| wifi_mac, bt_mac, ble_mac | mac, lowercase colon-separated | accepted | dropped |
| imsi | imsi, 14–15 digits | accepted | dropped |
| imei | imei, 15 digits | accepted | dropped |
| suci | suci, canonical 3GPP concealed subscriber id | accepted | dropped |
| guti | guti, PLMN + 6 hex AMF/MME id + 8 hex TMSI | accepted | dropped |
| tmsi | tmsi, 8 lowercase hex digits (or 12 for 5G-S-TMSI) | accepted | dropped |
| tpms_id | tpms_id, 8 lowercase hex digits | accepted | dropped |

The event has one matching identifier field, optional numeric RSSI (`rssi_dbm`),
raw stage, ephemeral retention and identifier privacy class. The fixtures use
synthetic provenance. The host check validates the contract independently of any
plugin build. See [the event schema](EVENT-SCHEMA.md).

### Reading an experimental estimate

The first eligible coarse appearance or vehicle description anchors a hypothesis
for the current window. A person example requires one unambiguous MAC and cellular
subscriber selector pair (one of IMSI, SUCI, GUTI or TMSI). The vehicle example uses a TPMS observation. Pairing allows 30 seconds
and a matching node with compatible zone or fixes within 30 metres. Multiple
candidates or incomplete pairings are listed separately. Only observations with
GPS no older than 60 seconds, outside recorded gaps, support a positive update.

These are illustrative parameters for a deterministic synthetic test. Start at
5% and add 1.5 to log odds for an independent consistent visit, reduced by
the lag in seconds divided by 60 and separation in metres divided by 60.
Observations within 120 seconds of the previous match count as one visit.
A changed description or simultaneous selector report over 1 km away replaces
that visit's contribution with −2. The estimate is capped at 99%. The displayed
range varies the prior from 1% to 10% and widens by five percentage points per
missing-location step up to 40 points on either side. This heuristic range has
no statistical confidence guarantee. The model has no measured real-world accuracy.
It cannot establish identity, intent, or whether someone followed the analyst.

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

The lab profile keeps the 15 synthetic identifier events through the edge and spool. The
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
The `associations` field reports these estimates only on synthetic inputs. Production profiles retain
no raw identifiers, so selector recurrence or association there requires an approved
minimized projection.

## What the synthetic review shows

The frozen scenario is expected to produce:

- Lab: 292 stored events including 15 synthetic identifier events; selector patterns for
  the repeated `wifi_mac`, `imsi`, `suci`, `guti`, `tmsi` and `tpms_id`, two appearance patterns and one enrolled pattern.
- Production: 292 stored events with 15 `audit.privacy_drop` events instead of identifiers;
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
pinned by full commit id. Checkout, dependency and browser setup, and artifact upload are the only network
steps; the pipeline itself is offline. The workflow needs no secrets, hardware or plugin
checkout, and keeps `contents: read`.

Experimental: this validates host correlation and privacy behavior on synthetic fixtures,
not hardware, real captures or field accuracy. See [North Star v1.4](NORTH-STAR.md),
[the ownership boundary](CORRELATION-BOUNDARY.md) and
[ADR-0055/ADR-0056/ADR-0057](ARCHITECTURE.md#adr-0055).
