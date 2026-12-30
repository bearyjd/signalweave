# Correlation and visualization ownership

**SignalWeave** (this repository, on GitHub) is the independent correlation and
visualization layer for finding patterns in **people** and **selectors**. Optional
plugins are the **raw data feeds**, maintained separately in
[barbed2369/signalweave-plugin-mobile-bt-tpms](https://git.grepon.cc/barbed2369/signalweave-plugin-mobile-bt-tpms)
on `git.grepon.cc`. The plugin repository has its own release cycle, source, examples
and tests; this checkout holds the accepted-event contract, SDK, built-in adapters and
host applications. Neither Git repository contains a checkout of the other.

The host works from accepted events. Correlation and visualization do not call plugin
code, open receivers or require a plugin to be online. A plugin update that keeps the
SDK, configuration and event contract stable needs no host release; a plugin that needs
a new event type or metadata key waits for a compatible host release first.

## Repository management and model split

- **Main repository (GitHub):** the visualization and correlation layer. Its analysis
  work, demos and tests should run on accepted events and **synthetic data** alone. Keep
  it friendly to **censored models**: no plugin checkout, live receiver, hardware, raw
  capture or external network is needed to change and verify analysis and visuals.
- **Plugin repositories (`git.grepon.cc`):** raw feeds and the heavy lifting — receivers,
  hardware I/O, decoding, capture parsing, packaging and releases. Maintain these
  separately with **uncensored models**. Plugins emit accepted events for the host and
  never need a host checkout to update when the event contract is stable.
- **The boundary:** only the SDK, configuration and event contract cross between
  repositories. Synthetic fixtures keep `provenance.synthetic = true`. Upgrade the host
  for new event types or metadata keys before a plugin relies on them; keep the host
  working when a plugin is absent.

## What crosses the boundary

- The edge validates observations against the [event schema](EVENT-SCHEMA.md).
  An accepted event carries its source node and sensor, event time, type, quality
  and provenance. Correlation reads accepted data.
- The host stitches accepted observations into inspectable **“seen again”** patterns
  over time, distance and direction, including different GPS coordinates. Person or
  appearance observations and selector observations stay distinct as source records,
  while an association record may link them under [North Star §7](NORTH-STAR.md#same-person-association-experimental)
  and [ADR-0058](ARCHITECTURE.md#adr-0058) with a bounded, review-window same-person or
  same-vehicle probability, evidence, uncertainty and alternative explanations. A pattern
  or association is an observation to review, not proof of identity, a persistent track
  or an identity graph. Production profiles retain no raw identifiers, so selector
  recurrence or association there requires an approved minimized projection; identifier
  events are lab/experimental.
- **Macro analysts** review longer histories and sites to extract meaning from patterns.
  **Tactical analysts** review one journey, day or recent window to answer a question such
  as **“Was I followed today?”**. Both views cite accepted events, coverage, uncertainty
  and alternative explanations.
- The radio timeline groups power readings by node, band and simulation status.
  A simulated reading cannot replace the peak of a live row. A blank cell means
  there was no measurement. Overlapping activity alone cannot identify a device,
  owner, relationship or intent.
- Private journey reports stay in the [owner journal](PRIVATE-JOURNEYS.md).
  Household timelines continue to use role checks. Keep derived observations
  subject to source expiry, withdrawal and access restrictions.
- Raw-feed plugins include the optional wireless identifier set (IMSI/IMEI, Bluetooth
  MAC, Wi-Fi MAC and TPMS), SDR rotation and the separate video/appearance workflow.
  Additional independently authored plugins use the [isolated SDK](PLUGIN-SDK.md).

## Synthetic Multi-INT fusion check

The host's offline analysis path is demonstrated without a plugin checkout, receiver,
hardware, raw capture or network:

```sh
.venv/bin/python scripts/multi_int_fusion.py --out /tmp/signalweave-fusion
.venv/bin/python scripts/multi_int_fusion.py --verify /tmp/signalweave-fusion
```

Scripted synthetic adapters send plugin-shaped identifier events for all six wireless
kinds alongside GPS, camera, enrolled-reference, contact, RF and weather observations
through the real edge, privacy filter, spool and core path. The lab profile keeps the
synthetic identifiers; the production profile drops them before spooling and writes a
checksummed review with no raw identifier values in its events, lineage, logs, transport
or artifacts. See [Multi-INT fusion](MULTI-INT-FUSION.md) and the
[CI workflow](../.github/workflows/multi-int-fusion.yml), which needs no secrets,
hardware or plugin checkout.

## Optional integration

SignalWeave retains its existing SDK, built-in adapters and receiver lifecycle.
The rotation implementation and starter plugin live in the plugin repository.
The edge imports the optional signalweave_plugins.rotation module only when
a local sdr configuration requests rotation. A missing package fails that
configuration. A running node reports an unavailable adapter instead of silently
opening a different receiver. Ordinary sensors, correlation and the dashboard work
without it.

Deploy a compatible plugin wheel to the edge Python environment and restart
the edge to select that version. Keep an older wheel to roll back. A plugin
update that keeps the SDK, configuration and event contract stable requires
no commit or deployment of the dashboard. Consumers need a compatible release
before a plugin can rely on new event types or metadata keys. Additional
independently authored plugins can use the [isolated SDK](PLUGIN-SDK.md).

## Verify the consumer independently

Run from the host checkout with the API and development dependencies installed.
The restricted Python path leaves out sensor packages, simulators and the edge.

```sh
.venv/bin/python -I -m pytest -o 'pythonpath=packages/event-schema packages/plugin-sdk packages/analytics apps/core apps/api' tests/test_timeline.py tests/test_dashboard_coverage.py tests/test_private_journal.py tests/test_private_journey_api.py
```

The isolated test covers radio rows, operator access, missing coverage, registered
equipment episodes, owner report handling and display text. It does not validate
hardware or install a plugin. Run it without checking out the plugin repository: the
visualization layer must keep working from stored accepted events alone.
