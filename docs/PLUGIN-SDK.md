# Plugin SDK (v1, unstable)

Source: `packages/plugin-sdk/signalweave_sdk/adapter.py`. `SDK_API_VERSION = "1"`.

## Contract

```python
class SensorAdapter(abc.ABC):
    def capabilities(self) -> Capabilities      # event types, timestamp precision, needs hardware
    def start(self) / stop(self)                # lifecycle
    def describe_zones(self) -> list[tuple[str, list[float]]]   # optional: property zones, never masks
    remote_settings = frozenset()               # names the server may change, e.g. {"zones"} (ADR-0010)
    def check_remote(self, key, value)          # raise ValueError if not acceptable; nothing is applied yet
    def apply_remote(self, key, value)          # apply what check_remote accepted; must not raise for it
    def poll(self, now) -> list[Event]          # may raise; supervisor isolates failures
    health: AdapterHealth                       # state, last_error, consecutive_failures, events_emitted, resource
```

Rules for adapter authors:
1. Never block `poll` indefinitely; do hardware I/O with timeouts.
2. Emit only schema-valid events; set `timestamp_uncertainty_ms` honestly.
3. No identifiers in production event types. Identifier-class events are for the lab profile and need `provenance.synthetic=true`.
4. RF adapters are **receive-only** and publish aggregates, not IQ, by default.
5. Declare capabilities truthfully (`requires_hardware`).
6. Use only the quality flags listed in [EVENT-SCHEMA.md](EVENT-SCHEMA.md#quality-flags). Any other flag
   gets the event dropped (`invalid_label`).

## Settings from the server
The dashboard can switch any configured adapter on or off, and replace the zones of an adapter that lists
`"zones"` in `remote_settings`. Nothing else can be pushed (the vocabulary is in
`packages/event-schema/signalweave_events/commands.py`). To accept zones, implement `check_remote` and
`apply_remote` as `CameraAdapter` does, and keep every zone named in `protected_zones` (the node's masked
zones) when you replace the list. The node calls `check_remote` for every change in a command first, so a
bad one leaves the node untouched. Disabled adapters get no `poll` and report `disabled`.

## Adding an adapter
1. Subclass `SensorAdapter`; set `adapter_name`, and `synthetic = True` if it invents data.
2. Register any new event type and its metadata keys in `signalweave_events/privacy.py`; unregistered
   events are dropped.
3. Add it to the registry in `apps/edge/signalweave_edge/config.py` so TOML can select it.
4. Test it without hardware: inject the device (see `SpectrumAdapter(source=...)`,
   `CameraAdapter(detector=...)`, the fake gpsd server).

## Plugins from other people (isolated)
Do not add third-party code to the registry. Configure it instead and it runs in a confined process
(ADR-0011):
```toml
[[adapter]]
type = "isolated"
id = "tank"
entry = "acme_tank:TankAdapter"          # a SensorAdapter, imported inside the sandbox
read_paths = ["/opt/plugins/acme_tank"]  # its code and data, read-only; never "/"
devices = ["/dev/ttyUSB1"]               # opened read/write; nothing else under /dev
settings = { interval_s = 30 }           # becomes the plugin's `config`
```
The plugin is written exactly like an in-process adapter. Differences it will notice: no network (only
`AF_UNIX` sockets), writes only to its working directory (private, deleted at exit), no environment
variables, `print` goes to stderr, 256 MB of address space (`memory_mb`), and `poll` runs while the
supervisor carries on, so a slow `poll` is answered on a later tick. Its events must carry the `sensor_id` and
`node_id` it was constructed with and an `event_type` listed in `capabilities()`; anything else fails the
adapter. `node.*` and `audit.*` types are the supervisor's alone and are refused even if listed, and no adapter
may have the id `supervisor`. Tests: `tests/test_isolated_plugins.py` and `tests/plugins/probe_plugin.py`.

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
Manifests, signing and per-plugin permission prompts (isolated plugins have fixed rules), analytics plugins, configuration schemas.
