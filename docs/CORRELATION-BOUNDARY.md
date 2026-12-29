# Correlation and visualization ownership

The owner maintains **signalweave-plugins** in a separate Git repository. Its
release cycle, source, examples and plugin tests are independent of this checkout.
The correlation and visualization work lives in **SignalWeave**. The two projects
share a data contract. Neither Git repository contains a checkout of the other.

## What crosses the boundary

- The edge validates observations against the [event schema](EVENT-SCHEMA.md).
  An accepted event carries its source node and sensor, event time, type, quality
  and provenance. Correlation reads accepted data. It does not call plugin code,
  open receivers or depend on a plugin being online.
- The radio timeline groups power readings by node, band and simulation status.
  A simulated reading cannot replace the peak of a live row. A blank cell means
  there was no measurement. Overlapping activity alone cannot identify a device,
  owner, relationship or intent.
- Private journey reports stay in the [owner journal](PRIVATE-JOURNEYS.md).
  Household timelines continue to use role checks. Keep derived observations
  subject to source expiry, withdrawal and access restrictions.

## Optional integration

SignalWeave retains its existing SDK, built-in adapters and receiver lifecycle.
The rotation implementation and starter plugin live in signalweave-plugins.
The edge imports the optional signalweave_plugins.rotation module only when
a local sdr configuration requests rotation. A missing package fails that
configuration. A running node reports an unavailable adapter instead of silently
opening a different receiver. Ordinary sensors and the dashboard work without it.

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
hardware or install a plugin.
