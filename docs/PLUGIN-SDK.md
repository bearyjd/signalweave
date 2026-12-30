# Plugin SDK (v1, unstable)

Source: `packages/plugin-sdk/signalweave_sdk/adapter.py`. `SDK_API_VERSION = "1"`.

The owner maintains optional plugins as raw data feeds in the separate
[signalweave-plugin-mobile-bt-tpms](https://git.grepon.cc/barbed2369/signalweave-plugin-mobile-bt-tpms)
repository. Plugin repositories do the heavy lifting (receivers, hardware I/O, decoding,
capture parsing and releases) and are handled by uncensored models. The SignalWeave host on
GitHub consumes their accepted events for correlation and visualization, works from
synthetic fixtures and works independently of plugin releases, keeping host analysis
friendly to censored models. Host analysis can present recurring observations and, under
[North Star §7](NORTH-STAR.md#same-person-association-experimental) and
[ADR-0058](ARCHITECTURE.md#adr-0058), bounded review-window same-person or same-vehicle
association probabilities from accepted selector and person/vehicle observations without a
persistent identity or identity graph. See [integration and ownership](CORRELATION-BOUNDARY.md).

## Contract

```python
class SensorAdapter(abc.ABC):
    def capabilities(self) -> Capabilities      # event types, timestamp precision, needs hardware
    def start(self) / stop(self)                # lifecycle
    def last_events(self) -> list[Event]        # optional: asked once after `stop`, when the sensor is switched off or
                                                # replaced or the node stops; what was seen before but could not be told yet. In-process only
    def describe_zones(self) -> list[tuple[str, list[float]]]   # property zones, never masks (cameras: needed for alert rules)
    def describe_lines(self) -> list[tuple[str, list[float]]]   # lines that things are counted at (ADR-0038). In-process only
    remote_settings = frozenset()               # names the server may change, e.g. {"zones"} (ADR-0010)
    def check_remote(self, key, value)          # raise ValueError if not acceptable; nothing is applied yet
    def apply_remote(self, key, value)          # apply what check_remote accepted; must not raise for it
    def poll(self, now) -> list[Event]          # may raise; supervisor isolates failures; the log repeats the
                                                # text only of ConnectionError(Reason("...")), `Reason` is in the SDK
    fault_pending = False                       # True: this poll's events came with a fault the next one raises
    ready = True                                # False: a quiet poll proves nothing yet (no "ok" or "recovered" for it)
    moving: bool | None = None                  # read only from an adapter with `motion = true` in its block (ADR-0046)
    def set_moving(self, moving)                # optional: told when the node moves or stands. In-process only
    def settings_id(self) -> str | None         # optional: fingerprint(dict) of the settings that decide counts or
                                                # levels, so that a change can be listed (experimental). In-process only
    health: AdapterHealth                       # state, last_error, consecutive_failures, events_emitted, resource
```

Rules for adapter authors:
1. Never block `poll` indefinitely; do hardware I/O with timeouts.
2. Emit only schema-valid events; set `timestamp_uncertainty_ms` honestly.
3. No identifiers in production event types. Identifier-class events are for the lab profile (production drops them). `wireless.identifier_observed`
   needs `kind` and its matching identifier key (`mac`, `imsi`, `imei`, `suci`, `guti`, `tmsi` or `tpms_id`) in normalized form; set `provenance.synthetic=true`
   for simulated values and `false` for real captures. Lab identifier events can support the bounded same-person or same-vehicle
   association probability (North Star §7, ADR-0058).
4. RF adapters are **receive-only** and publish aggregates, not IQ, by default.
5. Declare capabilities truthfully (`requires_hardware`).
6. `settings_id` returns `signalweave_sdk.fingerprint({...})`, a hash and never a setting. Leave out what names one
   device (a driver string). A server older than the `settings` key refuses the whole `sensor.adapter` event.
7. Use only the quality flags listed in [EVENT-SCHEMA.md](EVENT-SCHEMA.md#quality-flags). Any other flag
   gets the event dropped (`invalid_label`).

## Settings from the server
The dashboard can switch any configured adapter on or off, and replace the zones of an adapter that lists
`"zones"` (or its lines: `"lines"`) in `remote_settings`. It can also choose by name between settings prepared on the node
(ADR-0031), and switch the node to another version of its software that is already on it (ADR-0037). Nothing else can be
pushed (the vocabulary is in `packages/event-schema/signalweave_events/commands.py`). To accept zones, implement `check_remote` and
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
The plugin is written exactly like an in-process adapter. Differences it will notice: **no sockets** (see
below), writes only to its working directory (private, deleted at exit), no environment
variables, `print` goes to stderr, 256 MB of address space per process (`memory_mb`), a CPU limit (below), and
`poll` runs while the
supervisor carries on, so a slow `poll` is answered on a later tick. Its events must carry the `sensor_id` and
`node_id` it was constructed with and an `event_type` listed in `capabilities()`; anything else fails the
adapter. `node.*` and `audit.*` types are the supervisor's alone and are refused even if listed, and no adapter
may have the id `supervisor`. Tests: `tests/test_isolated_plugins.py` and `tests/plugins/probe_plugin.py`; a plugin
inside the full compose stack is `tests/compose_plugin_smoke.sh` (passed once, 2026-12-14, rootless podman on amd64).

### Container backend (experimental, ADR-0014)
For a kernel without Landlock (stock Raspberry Pi OS), add `backend = "container"` and `container_image` to the same
`type = "isolated"` block. Each plugin then runs in its own rootless podman container (`--network none`,
`--read-only`, `--cap-drop ALL`, `no-new-privileges`, `--pids-limit`, `--memory`, `--cpus`, `--pull never`), speaking
the same protocol (the start of a sensor removes its own leftover containers, matched by an owner id made from the OS user, node
and sensor id, Python prefix and working directory; two edges that share all of those must set a different `container_owner`
in the block, or one removes the other's live container); every event is still checked as above. `read_paths` are mounted read-only at the same path (the
files must be readable by the image's user, uid 10001), `devices` are passed with `--device`, the scratch directory
is a tmpfs. `require` defaults to `rlimit, seccomp, container`; `container_limits` (supervisor-attested: podman has
the cpu, memory and pids controllers) can be added to refuse a host that would ignore the limits. The CPU limit is
the container's `--cpus`, not the sampled one below. The image must hold `signalweave_sdk` (the project image does)
and already be local; the supervisor must run on the host, never inside a container, and no podman socket is
mounted anywhere. Tested on amd64 rootless podman only (`tests/test_container_plugins.py`,
`tests/container_backend_smoke.sh`); not on arm64, a Pi, or a kernel without Landlock.

### CPU limit (experimental)
| Setting | Default | Meaning |
|---|---|---|
| `cpu_percent` | 50 | average the plugin may use, in percent of **one** core |
| `cpu_window_s` | 30 | the period averaged over, 1 to 3600 |
| `cpu_seconds_max` | off | lifetime cap per plugin process (`RLIMIT_CPU`); it kills a healthy long-runner too |

Three layers. The plugin runs at nice 10. The node adds up, every 5 s, the CPU time of every process and
thread the plugin started, including ones that have exited, and kills all of them when the average is over the
limit; the adapter fails with "the plugin used more CPU than it is allowed" and is started again
`restart_after_s` after the kill. Seccomp stops a plugin from moving processes out of that count. The window
spans restarts, so exiting on purpose does not reset it. In practice a plugin may use `cpu_percent` x
`cpu_window_s` (15 CPU seconds by default) in a burst; a plugin spinning on one core was killed after 15 s
with the defaults.

### What a plugin cannot do
`socket()` fails for every family, so that a plugin cannot connect to a socket file that the node's user can
open (Landlock does not stop that). `socket.socketpair()` still works, for stream and seqpacket pairs only; its
ends are already connected and cannot be pointed elsewhere. What this breaks:
- syslog through `/dev/log` (Python's `SysLogHandler` drops the records without an error);
- D-Bus clients, including Bluetooth libraries that talk to BlueZ, and clients of any other local daemon;
- `multiprocessing` managers, and the `forkserver` start method (Python's default on Linux from 3.14).
  `Pool`, `ProcessPoolExecutor` and `multiprocessing` locks also fail, because `/dev/shm` is not in the file
  list. Threads, `fork`, `subprocess` and `asyncio` subprocesses work.

It also fails to: leave its process group (`setsid`, `setpgid`, `start_new_session=True`, `process_group=`);
install a `SIGCHLD` handler or ignore the signal; set a scheduling policy or I/O priority; set CPU affinity,
scheduling parameters or resource limits for any process id but 0 (so also not for one of its own threads by
id); change the priority of anything but itself and its group, or raise its priority (`os.nice(1)` works).

**Known breakage:** in a shell script run through `/bin/sh` where that is dash, `wait` for a background job
**hangs**, because dash needs the `SIGCHLD` handler (bash is not affected). Orphaned grandchildren stay as
zombies until the plugin process ends.

**Not caught:**
- What happens between two samples when the plugin process ends: CPU time of its processes that had already
  exited unwaited, or were orphaned, since the last sample is lost. That is at most 5 s on every core, once per
  restart. A burst inside one sample interval is also seen only afterwards.
- Kernel work that is not charged to the plugin's processes.
- The limit is per plugin, not for all plugins together, and restarting the node clears the count.
- The node measures from its own polling loop; if that loop is blocked, the check is late.
- Signals: the seccomp filter refuses the kill family to any process but the plugin's own, which also means a
  process the plugin forks gets EPERM from `raise()`, `abort()`, `Popen.kill()`/`terminate()` and
  `subprocess.run(timeout=...)` (it raises PermissionError on timeout). Only Landlock ABI 6 stops signalling
  through SIGIO ownership (`fcntl` F_SETOWN with F_SETSIG), so `signals_scoped` is in the default `require`
  and a plugin is refused on older kernels; removing it leaves the supervisor open to SIGSTOP/SIGKILL.
- The supervisor's launch directory is dropped from the readable paths only when it equals a `sys.path` entry;
  a `sys.path` entry that is an ancestor of it still makes it readable.
- With `seccomp` removed from `require` on a host that lacks it, a plugin can leave the count easily.
- Number of processes (a fork bomb), disk traffic, and memory across processes (the limit is per process)
  are not limited. `cpu_seconds_max` is per process: each `fork` starts again from zero.
- Whether nice 10 keeps the node responsive on a loaded machine has not been measured.

### Manifest (`plugin.toml`)
Optional, shipped beside the plugin's code. Name it in the node's config instead of `entry`:
```toml
[[adapter]]
type = "isolated"
id = "tank"
manifest = "/opt/plugins/acme_tank/plugin.toml"   # absolute path; do not also give `entry`
read_paths = ["/opt/plugins/acme_tank"]           # still the only thing that grants anything
devices = ["/dev/ttyUSB1"]
```
```toml
# /opt/plugins/acme_tank/plugin.toml
name = "acme_tank"                 # lower-case label; must equal adapter_name
version = "1.2"                    # must equal adapter_version
sdk = "1"
entry = "acme_tank:TankAdapter"
event_types = ["contact.state"]    # every one registered; the plugin may declare only these
requires_hardware = true
synthetic = false
devices = ["/dev/ttyUSB1"]         # optional: what it needs under /dev
read_paths = ["/opt/plugins/acme_tank"]   # optional: directories it needs to read
```
The first seven keys are required, any other key is an error, the file is at most 16 KiB and each list at most
32 entries. A manifest **never grants anything**: if it needs a device or a path the node's config does not
give (a path must be inside a listed `read_paths` entry), the plugin is not started. It does not reduce what
the config grants either: the plugin gets exactly the config's `read_paths` and `devices`. It is also refused if
what runs reports another name, version, SDK version, `synthetic` or `requires_hardware`, or declares an event
type the manifest does not list. A refused plugin shows as a failed adapter with a fixed message; the rest of
the node runs. A manifest is **not a signature**: the plugin reports its own name and version, so this catches
mix-ups and undeclared behaviour, not a hostile author.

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
Signing (a manifest has no signature field until ADR-0013 settles how images and code are signed, and a
signature nothing verifies would mislead), per-plugin permission prompts (isolated plugins have fixed rules), analytics plugins, configuration schemas.

## Approved SDR summary bridge (experimental)

An existing receiver can call `signalweave_adapter_sdr.summary.SummaryAdapter.offer`
in process. Supply the sensor and node names and explicit boolean synthetic flag at construction.
Call `start()` before offering data. Stop clears pending samples.
Offer a timezone-aware observation time and stable event ID, a registered band label,
calibration status, power, floor, occupancy between zero and one and overflow/suspect flags.
Only use calibrated true for dBm from a verified profile. A producer must mark unknown
calibration false. Suspect readings emit health diagnostics only. No RF device is opened.
The adapter accepts up to 64 queued events and drains at most 16 per nonblocking poll.
Poll rejects future samples and samples older than 15 seconds.
False means the record was refused. Check `dropped` for queue losses, stale samples and shutdown losses.
This is an SDK interface. There is no live connection to Pico or automatic service discovery.
