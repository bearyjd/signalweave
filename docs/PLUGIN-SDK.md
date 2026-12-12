# Plugin SDK (v1, unstable)

Source: `packages/plugin-sdk/signalweave_sdk/adapter.py`. `SDK_API_VERSION = "1"`.

## Contract

```python
class SensorAdapter(abc.ABC):
    def capabilities(self) -> Capabilities      # event types, timestamp precision, needs hardware
    def start(self) / stop(self)                # lifecycle
    def describe_zones(self) -> list[tuple[str, list[float]]]   # optional: property zones, never masks
    def poll(self, now) -> list[Event]          # may raise; supervisor isolates failures
    health: AdapterHealth                       # state, last_error, consecutive_failures, events_emitted, resource
```

Rules for adapter authors:
1. Never block `poll` indefinitely; do hardware I/O with timeouts.
2. Emit only schema-valid events; set `timestamp_uncertainty_ms` honestly.
3. No identifiers in production event types. Identifier-class events are for the lab profile and need `provenance.synthetic=true`.
4. RF adapters are **receive-only** and publish aggregates, not IQ, by default.
5. Declare capabilities truthfully (`requires_hardware`).

## Adding an adapter
1. Subclass `SensorAdapter`; set `adapter_name`, and `synthetic = True` if it invents data.
2. Register any new event type and its metadata keys in `signalweave_events/privacy.py`; unregistered
   events are dropped.
3. Add it to the registry in `apps/edge/signalweave_edge/config.py` so TOML can select it.
4. Test it without hardware: inject the device (see `SpectrumAdapter(source=...)`,
   `CameraAdapter(detector=...)`, the fake gpsd server).

## Supervision
`EdgeNode.tick` wraps every `poll`. 1 failure -> `degraded`; 5 without recovery -> `failed`. Recovery
means the adapter returned events, or raised nothing for 120 s (an empty `poll` proves nothing);
healthy adapters send an `ok` heartbeat every 5 minutes. Time intervals with
`signalweave_sdk.seconds_since` so that a wall-clock step cannot stall periodic work, and reset "quiet
for too long" timers with `not_after`. A raising adapter
does not affect others. An adapter that **blocks** does: polling is single-threaded, so do slow I/O
with timeouts or on your own thread (the camera's live reader does).

## Simulation helpers
`signalweave_sdk.simulated.SimulatedAdapter` (seeded, scripted outages) and `PeriodicMixin`.

## Not yet defined
Out-of-process plugins, manifests and permissions, signing, analytics plugins, configuration schemas.
