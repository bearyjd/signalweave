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
  Note over E,B: up to a window of events is published without waiting in between (ADR-0012)
```

## Components

| Directory | Contents | State |
|---|---|---|
| `apps/edge` | Config, supervisor, privacy filter, spool, MQTT transport | proven in simulation + containers |
| `apps/core` | Ingest, store, retention sweep, hash-chained audit, rate limit, Home Assistant states | proven in simulation + containers; HA tried with made-up data |
| `apps/api` | Local accounts, roles, queries, export/delete, metrics, dashboard | tested; headless-browser checked |
| `apps/lab` | Consent store, synthetic fixtures, experiments | tested |
| `adapters/gps` | sim, `gpsd` | gpsd tested against a fake server; run with a receiver indoors, never a fix |
| `adapters/sdr` | sim, `spectrum` (SoapySDR/file/synthetic) | DSP tested on synthetic IQ; SoapySDR tried briefly on one bladeRF (experimental) |
| `adapters/vision` | sim, `camera` (masks, detector, tracker, zones) | tested on video files; one USB webcam, one person counted once |
| `adapters/environment` | sim weather, `presence` (enrolled devices; how many others, if set, ADR-0048) | tested on a fixture neighbour table |
| `packages/*` | Event schema and privacy policy, adapter SDK, analytics | tested |

## Data stages

`raw -> normalized -> derived -> aggregate -> audit`, carried in each event's `stage`. IQ samples
and camera frames are never events: they stay inside the adapter that read them (one masked
preview frame may be written, if enabled).

## Architectural decision records

| ADR | Title | Status |
|---|---|---|
| 0001 | Python for the MVP | accepted |
| 0002 | MQTT v5 transport, SQLite spool, application-level acknowledgement | accepted |
| 0003 | SQLite first | accepted |
| 0004 | Privacy enforced in code, fail closed | accepted |
| 0005 | Wrap mature projects | accepted |
| 0006 | Licence | accepted |
| 0007 | Lab is separate | accepted |
| 0008 | Dependency-free dashboard | accepted (for the MVP) |
| 0009 | Heartbeats distinguish quiet from blind | accepted |
| 0010 | The server pushes settings to nodes | accepted |
| 0011 | Third-party adapters run in a confined process | accepted; the feature is experimental |
| 0012 | The edge publishes a window of events without waiting for each one | accepted |
| 0013 | Package hashes, image signing and pinned CI actions | partly implemented (hashes and pinned actions done; signing not done) |
| 0014 | A container per plugin where the kernel has no Landlock | accepted; experimental |
| 0015 | Rain is rolled up per 15 minutes, and triggers keep the rollup in step with deletion | accepted |
| 0016 | Node instance numbers and duplicate node id detection | accepted |

Later records (0017 on) give their status under their own heading. Lists headed "Owner to confirm" in them were accepted
as built on 2026-12-29 (ROADMAP.md).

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
ADR-0012 replaces that one outstanding publish with a bounded window of unacknowledged ones.

### ADR-0003: SQLite first
Accepted. Enough for one property. Move to PostgreSQL (partitioned) when concurrent writers or
long-range queries need it. TimescaleDB is split-licensed; not needed yet.

### ADR-0004: Privacy enforced in code, fail closed
Accepted. A shared policy (`signalweave_events/privacy.py`) admits only registered event types and
metadata keys, and rejects identifier-shaped values. It runs at the edge and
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

### ADR-0010: The server pushes settings to nodes
Accepted (2026-12-12, by the project owner: "direct push"). An admin can change a node's settings from
the dashboard and they apply at once, with no approval step on the node.

**Mechanism.** The API writes a command to core's database; core signs it and publishes it to
`signalweave/v1/<node>/commands` (core may write, only that node may read, per the broker ACL). The node
checks the signature, applies the change, and answers with a `node.command` event. Core publishes again
every 30 s until it sees the answer or the command expires (1 h), so a node that is offline or restarting
still gets it, and the node ignores repeats by sequence number. Of each node only the oldest unanswered command is
published; the next one waits until that is answered or has expired, and its own hour begins when it is first sent.
Otherwise a node that was away could get a later command first and refuse the earlier one as a repeat. At most five
commands of a node wait.

**An "off" never waits.** A command that only switches sensors off, also the stop of a consent that ended, is published at
core's next look (every 10 s) and is never one too many. In the same transaction the waiting commands of the node are put in
order (`_put_in_order`):
- What a later command switches off is taken out of every older one, before anything is numbered again. So what is left of a
  mixed command as an "off" cannot go ahead of an older "on" that would then undo it. An older "off" stays, because the later
  command may be refused as a whole (it names a sensor that the node no longer has) and the stop of a consent is withdrawn when the
  consent is renewed. It goes only if a person's later "off" lasts at least as long and names nothing that the older one does not,
  so that the node cannot refuse the one and accept the other.
- What is left gets new numbers behind the "off", in the order in which it was given, and an audit record that names the old one
  (`again`). When a command was given and until when it is good do not change, however often this happens.
- The old rows are closed as `expired` with the reason `replaced` ("Replaced" on the page). It is no state of its own because the
  released version cannot show one it does not know, and somebody may have to go back to it.

The node refuses the old numbers from then on, so a late copy cannot undo the "off". The same is done when the node has answered a later
command and not an earlier one (that one was lost), then also without what a later applied command changed. Core sees this from the
table each time it looks for what to send, not when the answer arrives, so a crash in between leaves nothing out of order, and
the waiting rows of the version before are settled at the first look. A rule without new numbers would need a node that takes
commands out of order, which the released one does not. Core refuses to queue or publish a command that is over 16 KB when
signed (`too_large`): a node drops such a message unread, and what waits behind it would wait for nothing.
`tests/test_settings_model.py` runs random orders against a real core and node.

**Nothing is carried out twice.** The node may have carried out the command under its old number while the answer is late, and the node or
its terminal may have decided something else since (a choice was given up, `sensor use`). So a command with a new number lists those that it
had before (`was`, at most 50; then it runs out), unless it only switches sensors off, which undoes nothing. The node keeps the numbers of the last 200 commands that it
carried out in `remote.json`. If it did one of those listed, it answers "applied" and does nothing. If it cannot know (its state was lost, or the number is from before
it kept them), it refuses with `failed`, and a person decides. After a lost state "before" is judged by the node's clock: if that is
behind, it can take an old number for a new one. When "applied" arrives for an old number, core closes the copy that waits.
- `was` goes only to a node that has reported choices (ADR-0031), which core keeps as a row of `settings` so that it outlives the events, because the released version refuses a key that it does not know. **For every
  other node, also one of this version without `[[option]]` blocks, it remains as it was:** an "on" or zones can be carried out a second time when an "off" went ahead of
  them and the first answer is late. Such a node has no choices to undo, but a sensor that was switched off in between by an ended consent
  or a person stays off, because core takes it out of what is sent again.
- If a node had choices and went back to the released version, it refuses such a command, and a person sends it again.

**The answer can be late.** The node's answer leaves with its stored events, in order. After a long outage it comes when
those have been sent (a review of this change found 302 s for 20,000 events; not tried on a Pi), and until then any other change
waits. The node has carried out the command by then; only core does not know it yet. The node's word wins over core's own
guess: "applied" also corrects a command that core had closed as expired, replaced or refused.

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
- An "off" is saved before the sensor is stopped, so a driver that takes the node down with it does not come back. If it cannot
  be saved (full disk), the sensor goes off at once all the same, but the answer is `rejected` with the reason `failed`, because a
  restart would undo it; of that command nothing else is done. The node tries to save it again every five minutes. The page then shows the change as refused and the
  sensor as off. Core sends only the stop of an ended consent again by itself. An "on" is saved after the sensor has started: one that
  crashes the node must not be started for ever.
- The node keeps what it applied in `/data/remote.json` and restores it on restart. A disabled adapter is
  reported (`sensor.health` state `disabled`, repeated as a heartbeat), so it does not look like a failure.

**Widened by ADR-0031** (experimental, only for a node whose installer asked for it): a command may also choose, by name,
between settings that were prepared on the node.

**Widened by ADR-0038:** a command may also replace a camera's lines.

**Widened by ADR-0037** (experimental, only for a node installed with `--remote-updates`): a command may also name the version of the
software that the node changes to, out of those that are already on it.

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
- Sockets (seccomp): `socket()` fails for every family (changed 2026-12-14: Landlock does not stop `connect()`
  to a socket file, so a plugin could reach, for example, the user's systemd or D-Bus socket and leave the
  sandbox). `socketpair()` is allowed for stream and seqpacket pairs, which cannot be re-aimed; not datagram,
  which can. So do `ptrace`, `process_vm_*`, `bpf`,
  `perf_event_open` and `io_uring`. Landlock also denies TCP bind/connect and, on kernels with ABI 6, signals
  to processes outside the sandbox. Calls from a foreign ABI (x32, 32-bit) kill the process.
- Memory, open files and file size limits; no core files; an empty environment (no `SW_*` values, no keys);
  its own session; stdout redirected so that a stray `print` cannot corrupt the protocol.
- CPU (added 2026-12-14, experimental): nice 10; the supervisor adds up the CPU time of the child's process
  group every 5 s (live processes and the children they have reaped) and kills the group when the average over
  `cpu_window_s` (30 s) exceeds `cpu_percent` (50, of one core). So that nothing can leave that count, the child
  is a subreaper and seccomp refuses `setsid`, `setpgid`, `CLONE_PARENT`, `clone3` (libc falls back to
  `clone`), any new `SIGCHLD` action, and giving up the subreaper role. So that it cannot act on the
  supervisor it also refuses `sched_setscheduler`, `sched_setattr`, `ioprio_set`, and `sched_setaffinity`,
  `sched_setparam`, `prlimit` and `setpriority` unless aimed at the caller itself (`os.nice` still lowers
  priority; `RLIMIT_NICE` 0 stops it being raised). Refusing the `SIGCHLD` action makes `wait` hang in dash
  scripts and breaks `multiprocessing`'s forkserver. `cpu` in the sandbox report says the priority and subreaper role
  took effect; it can be put in `require` but is not there by default, for compatibility. What is not caught
  is listed in PLUGIN-SDK.md.
- Manifest (optional): `plugin.toml` names the entry point and what the plugin expects. It changes no grant:
  the config's are what apply, and a plugin that needs more, or does not match its manifest, is refused. It is
  not a signature.
- Fail closed: the child reports which layers took effect and the supervisor refuses a plugin when a layer in
  `require` (default: `rlimit`, `landlock`, `seccomp` and `signals_scoped`) is missing. A kernel without Landlock or
  seccomp means no isolated plugins. `signals_scoped` (Landlock ABI 6, Linux 6.12) joined the default on 2026-12-15:
  seccomp cannot stop a plugin from signalling the supervisor through SIGIO ownership (`fcntl` F_SETOWN with
  F_SETSIG), so on a kernel below ABI 6 (Landlock present, no signal scope) a plugin is refused unless the config
  shortens `require`, which leaves the supervisor open to SIGSTOP and SIGKILL from that plugin.

**What the supervisor checks on every event** the plugin returns: the event schema, that `sensor_id` and
`node_id` are the ones it gave the plugin, that `event_type` was declared in the plugin's capabilities, and a
cap on events per reply. A violation fails the adapter (the event is never released). Events then pass the
same privacy filter as any adapter's, so identifiers are still stopped there.

**Never blocks.** `poll` sends a request, returns what has arrived, and a plugin that does not answer within
`poll_timeout_s` is killed. A dead plugin is restarted no sooner than `restart_after_s` (30 s). Failures reach
the normal degraded/failed handling with the exception type only, never text from the plugin.

**Not available on stock Raspberry Pi OS.** Measured on a Pi 5 (kernel 6.18.65+rpt, 2026-12-13): the kernel has no
Landlock (`CONFIG_SECURITY_LANDLOCK` is not set), so isolated plugins refuse to start there (fail closed). Seccomp is present. Options: a
kernel with Landlock ABI 6 (Linux 6.12 or later; an older Landlock is now refused too, see ADR-0011), a custom Pi kernel, or confining plugins another
way (a container per plugin).

**What it does not give you.** The CPU limit is sampled, not a hard cap. It does not stop the plugin reading what the allow
list includes (a wide `read_paths` defeats it, and `/` is refused); it does not hide what the plugin senses
from the plugin; a device in `devices` is fully usable by it; and it cannot stop a plugin from emitting
plausible but false readings. Linux only. Reviewing a plugin's code is still the first control.

**Cost of reversing.** Low: the type is additive and nothing else depends on it.

### ADR-0012: The edge publishes a window of events without waiting for each one
**Status: accepted** (2026-12-14). In `tests/two_host/flaky-link.sh` with 300 ms each way it delivered 176 to 188
events in 45 s (3.9 to 4.2/s, all that the four simulated sensors produce) against 69 in 45 s without it. The other
four two-host tests and the three stack tests passed, run once each on one machine. Of the three runs of
`flaky-link.sh` one passed as a whole; the other two passed the delay phase and then failed the acks-lost phase
on a fault in the test. The MQTT client sends a PINGREQ every 15 s even while publishing, so a PINGRESP lost to
the cut ends the connection 15 s after that ping; the edge's next connection was not cut, and about 2.4 kB of
handshake and replies reached it inside the measuring window. Reproduced on purpose on 2026-12-14 by placing the
cut just after a ping (2 of 2 trials; 7 s and 14 s after a ping, 4 of 4, nothing arrived in the window). The test
now cuts broker->edge on new connections too, and with that change it passed three
times in a row (2026-12-14, one machine). The phase still needed a second attempt in passing
runs, because it read the proxy's counters after the lost acknowledgements had been counted. The proxy now records them
as it makes the cut, and the phase also requires stored events for which the edge has no PUBACK: five runs in a row
passed at the first attempt, with 8 such events in each (2026-12-15, one machine).

**Problem.** The edge published one event, waited up to 5 s for the broker's acknowledgement (PUBACK), then published
the next, and it did this for up to 500 spooled events inside the same loop that polls the sensors. Measured in
`tests/two_host/flaky-link.sh` with a 600 ms round trip: about 1.6 events/s delivered of about 4/s produced, a backlog
that grew for as long as the link stayed slow, and no sensor polled while a long flush ran. Nothing was lost, but a
slow link turned into late data and missed polls.

**Decision.**
1. *Publishing never waits.* `publish` hands the event to the MQTT client and returns. While the node is not connected
   it raises at once, as before, so the spool stays the durable buffer; the client holds at most one window in flight.
2. *A bounded window.* At most `SW_PUBLISH_WINDOW` events (default 16, at most 20, which is the MQTT client's default
   in-flight limit, so the client never holds back a message counted as sent) may be waiting for a PUBACK. When the
   window is full the flush stops and tries again a moment later. A PUBACK that refuses the message still frees its
   place (counted as `publish_refused`); the event is offered again after the normal 30 s.
3. *A stall guard.* While the oldest unacknowledged publish is more than 2 s old, nothing new is sent. On a fast link
   this never triggers. On a slow or throttled one it turns the window into "send a batch, wait for it", so the node
   cannot pile data into a link that is not moving, and keepalive traffic is not stuck behind a queue.
4. *What counts as delivered does not change.* An event is finished only when **core** confirms it (ADR-0002). The
   PUBACK is used for two things only: to free a place in the window, and to start the 30 s timer after which an event
   core has not confirmed is published again. That timer starts at the PUBACK, as it did before, not at the send.
5. *Events in flight are not sent twice.* An event that has been handed over and has no PUBACK yet is skipped by the
   next flush. The stall (2 s) and stale (90 s) clocks run only while connected. On reconnect every entry's clock
   restarts, because the MQTT client sends them all again with the same message id, and a reconnect frees no place in
   the window. If no PUBACK comes for 90 s an entry is given up on: it becomes eligible again, a counter (`stalled`)
   goes up, and the window is halved, at most once per 90 s however many entries one stall expires (never below 1).
   Each successful PUBACK for an entry that was not given up on widens the window by one.
6. *Flushing is decoupled from polling.* Sensors are polled on the tick as before. Between ticks the node flushes about
   every 100 ms. A flush costs two small spool queries and no network wait, so a tick takes the same time on a slow
   link as on a fast one.
7. *The acknowledgement mode is required with MQTT.* Without it a hand-over would count as delivery, which would be
   at-most-once. The node refuses to start that way. The in-memory transport used by tests and simulation is
   unchanged.

**What stays as it is.** At-least-once delivery with dedupe in core on (`node_id`, `event_id`); the spool, its eviction
limit and its erasure of delivered content; the 15 s keepalive and the 15 to 30 s it takes to notice a dead link;
QoS 1; the broker configuration; core; the rate limit per node (core still defers what exceeds it, and the edge still
retries). Arrival order was never guaranteed, because retries already reorder events, and nothing in core depends on it.
(Amended 2026-12-28: the spool offers rows that were never published first, then those tried longest ago, so rows that
core keeps deferring do not stand in front of newer ones; an event deferred for its timestamp costs no rate token. A
withdrawal notice and a repeated command answer are sent again even when their id is finished in the spool.)

**Consequences.**
- On a link with a 600 ms round trip the edge can deliver up to a window per round trip instead of one event.
  Measured 2026-12-14 in that test, unchanged, on podman on one workstation (300 ms each way, 45 s), three runs: 184,
  188 and 176 events stored (4.09, 4.18 and 3.91/s; baseline 4.14, 3.92 and 4.11/s), peak backlog 4, 8 and 4. A
  run of code without the change stored 69, with a peak backlog of 84. This shows that the edge keeps up with about
  4 events/s on that link, not how much more the window could carry.
- **An earlier "no gain" result (70 events, peak backlog 84) was wrong.** The two-host scripts never build: they run
  whatever carries the tag `signalweave:local`. That run used an image built before the change (its `transport.py`
  has no publish window); the first image holding the change was built by the stack test that ran just after it.
  `tests/two_host_run.sh` now builds from the tree before running them.
- A dead link that has not been noticed yet now receives up to one window of events instead of one. They stay in the
  spool and the client sends them again when it reconnects, so each reconnect can produce up to one window of
  duplicates. Core answers them as duplicates.
- A node killed with events in flight sends them again at the next start; core dedupes.
- On a link slower than about one window per 90 s (roughly 90 bytes/s with the default window and typical events) the
  window settles lower; it reaches 1 only below about one event per 90 s. Each stale step sends some events twice.
  Still no loss.
- Between ticks a flush hands over at most one window each 100 ms (about 160 events/s). That is above core's limit of
  50 events/s per node, which therefore still sets the sustained rate on a fast link (by design; not on the slow link measured above).
- Memory is bounded: the MQTT client queue is limited to twice the configured window. Events are at most 64 KiB where
  the broker enforces it (the secure profile), about 2 MiB at peak.
- New numbers in the node's `status()`: `in_flight`, `publish_window`, `stalled`, `publish_refused`.

**Alternatives considered.** Publishing from a second thread with the old blocking call: sensor polling would be free,
but throughput would still be one event per round trip and the spool would need to be shared between threads.
Batching several events into one MQTT message: fewer round trips, but it changes the wire format, core's ingest and
the per-event acknowledgement, and one bad event would affect its neighbours. QoS 2: no duplicates between edge and
broker, but it does not prove storage in core, which is what ADR-0002 is about, and it doubles the round trips.
An unbounded window: fastest on a good link, and it overruns a throttled one.

**Tests.** `tests/test_pipelined_delivery.py` (a flush never waits; nothing in flight is resent; stall and stale
rules; a simulated 600 ms link keeps up with four sensors and no tick exceeds 50 ms; loss, duplication and reordering
end with every event stored once). `tests/test_mqtt_transport.py`: the dead-link test now asserts no wait at all and
at most one window handed over, with nothing more after a
reconnect until PUBACKs free places, in place of "one publish, one wait". `tests/two_host/flaky-link.sh`: the delay phase
now requires 0.6 of the nominal rate, up from 0.2.

**Cost of reversing.** Low. `SW_PUBLISH_WINDOW=1` gives one event at a time again (still without blocking the polls);
the wire format, the spool and core are untouched, so the previous transport can be restored without a migration.

### ADR-0013: Package hashes, image signing and pinned CI actions
**Status: partly implemented (2026-12-16).** Item 1 (hashes) is done for the base image, which CI's `image` job builds for amd64 and arm64; the build with `requirements-vision.txt` has not been run there; item 2 (signing) is a documented procedure only (docs/RELEASING.md), untested, no image is published; item 3 (actions) is done as of 2026-12-16: every `uses:` in `ci.yml` is pinned by commit id (looked up and verified with the GitHub API), `check_hashes.py` fails on a tag, and Dependabot is the one update tool (Renovate is not used). The pinned workflow runs on GitHub. Implemented: `requirements-base.txt` and `requirements-vision.txt` generated with `uv pip compile --generate-hashes` (from the local uv cache, `--offline`), the Dockerfile `FLAVOUR` argument replacing `EXTRAS`, and `scripts/check_hashes.py` with `tests/test_supply_chain.py`. `constraints.txt` is kept as the input to the compile. Not yet checked: that the vision hashes cover the aarch64 wheels, and whether Dependabot regenerates the hashes.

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
   `github-actions` and is the chosen tool (owner decision; no Renovate), with major and minor bumps of the python base
   image and `prom/prometheus` `latest` ignored. Done 2026-12-16.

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

### ADR-0014: A container per plugin where the kernel has no Landlock
Accepted as **experimental** (proposed 2026-12-14, implemented 2026-12-16 as `backend = "container"` of
`type = "isolated"`). Verified only on one amd64 host with rootless podman 5.7.0 (kernel with Landlock ABI 8):
`tests/test_container_plugins.py` (stand-in engine, no container) and `tests/container_backend_smoke.sh` (real
podman). **Not verified**: the plugins in an arm64 image (CI runs the image, not the plugins), a Raspberry Pi, a host whose kernel has no Landlock (on the
test host Landlock also took effect inside the container, so the container-only path was not exercised for real),
`--device` passing, Docker, cgroup limits on a host where podman lacks the controllers (only reported, see below).

**Problem.** Isolated plugins (ADR-0011) need Landlock for their file allow-list. Stock Raspberry Pi OS has
none (measured on a Pi 5, kernel 6.18.65+rpt), so plugins refuse to start on the main target hardware.

**Decision.** On such a host the supervisor starts each plugin as its own container, with the same
JSON-lines protocol on stdin/stdout and the same per-event checks:
```
podman run -i --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --user <uid> --pids-limit 64 --memory 256m --cpus 0.5 -v <plugin dir>:/plugin:ro [--device ...] \
  <image> python -m signalweave_sdk.child
```
- The mount namespace takes Landlock's place: the plugin sees the image, its own directory and the devices
  passed in. The manifest and the node config still decide what those are.
- The required layers become `rlimit`, `seccomp` and `container`. The child cannot attest the last one, so the
  supervisor does, having started it. Landlock is not required in this mode, and only in this mode.
- `--cpus`, `--memory` and `--pids-limit` are hard cgroup limits, which also closes the gaps of the sampled CPU
  limit. Whether rootless podman on a Pi enforces them depends on cgroup delegation, which has to be checked.
- The supervisor must run on the host (as in the Pi quick start). A podman socket is **never** mounted into
  the edge container: that would hand whoever controls the edge the host user's containers.
- Killing a plugin means removing its container, not only killing the `podman run` client.

**As built.** The command line is `IsolatedAdapter._container_argv`; it adds `--pull never` (the image must
already be local), `--tmpfs /scratch` (the plugin's only writable place), `--label signalweave.plugin=1`, the
plugin's `read_paths` as same-path read-only mounts, and sets `PYTHONPATH`, `HOME` and `TMPDIR` explicitly (the host
environment is not passed). The child inside still applies rlimit, seccomp and, where the kernel has it, Landlock.
`require` defaults to `rlimit, seccomp, container`. `container` and `container_limits` are set by the supervisor
only, overriding whatever the child reports, and are never sent to the child. `container_limits` is true when
`podman info` lists the cpu, memory and pids cgroup controllers; when it is false the `--cpus`, `--memory` and
`--pids-limit` flags may be ignored, and the sampled CPU limit is not used in this mode either, so the CPU limit
is then absent (add `container_limits` to `require` to refuse such a host). The `podman run` client is killed and
the container removed by name; if the supervisor dies, the closed stdin ends the child and `--rm` the container.
Every event is checked by the same validator as before.

**Costs.** Needs podman on the Pi (an install with sudo) and an arm64 image, which has not been built. A
container start is slower than a process start and each plugin costs more memory. A second code path for
confinement has to be tested.

**Alternatives.** An Ubuntu kernel on the Pi, if it has Landlock ABI 6 (Linux 6.12 or later; not checked) and needs no new code;
a custom Raspberry Pi kernel with `CONFIG_SECURITY_LANDLOCK`, which has to be rebuilt at every update; a
separate user account per plugin with systemd sandboxing, which needs root to set up.

**Cost of reversing.** Low: it would be an additional launch mode behind the same protocol.

### ADR-0015: Rain is rolled up per 15 minutes, and triggers keep the rollup in step with deletion
Accepted (2026-12-14). Measured on one amd64 host with synthetic data only (`scripts/bench_summary.py`).

**Problem.** The long-range summary reads the rain flag of every weather observation: about 525,000 rows for a year
at one a minute. A stored total is the usual answer, but a total that outlives its events is data that was deleted
and is still there.

**Decision.**
1. *One rollup: rain.* `rollup_weather(bucket, observations, raining)`, where `bucket` is the start of a 15-minute
   UTC interval. No node, sensor, zone or other column: it holds less than the events do. Camera, vehicle, person,
   presence and zone data are not rolled up.
2. *15 minutes* because every time-zone offset in use is a multiple of it, so local days can be rebuilt for any
   `tz`. If a zone's offset is not a multiple, or changes inside a bucket, the summary reads the observations instead.
3. *The database maintains it, not Python.* `AFTER INSERT` and `AFTER DELETE` triggers on `events` add to and
   subtract from the bucket, so no delete path (retention, range deletion, raw SQL, a process running older code)
   can leave it behind. **A rollup row exists only while at least one of its source events exists, and it is removed
   in the same transaction as the last one.** `secure_delete` and the WAL truncation cover it: it is the same database.
   *Exception since 2026-12-22, SQLite only:* a range deletion and the retention sweep hold the write lock, drop the
   delete trigger, subtract the doomed events from their buckets in one statement, delete them and create the trigger
   again, all in one transaction. No other connection can write while the trigger is missing, and a failure at any
   point rolls the trigger back with the rest. A new bulk delete must go through `CoreService._delete_matching` or
   leave the trigger alone. PostgreSQL always uses its trigger.
4. *Events are never updated or replaced.* The triggers rely on this. Code that did `UPDATE events` or
   `INSERT OR REPLACE` would need triggers of its own.
5. *Backfill once, by core.* A database without the `rollup_weather` setting is rebuilt from its events when core
   (or a simulation or script) opens it. The API never does: the rebuild holds the write lock, which an API upgraded
   first would hold against a running core. Until the setting exists the summary reads the observations, as before.
   `CoreService.verify_rollups()` recomputes the totals and compares.
6. The answer stays exact: the part of the first bucket after the start of the window is counted from the events.

Separately, with nothing stored and the same answers: the summary reads only node, sensor, time and state of the
camera heartbeats, and a query for a type prefix without a limit is bounded as a range of `event_type`, so that the
`vision.` events are found through the index instead of by scanning every row in the window.

**Measured.** Synthetic year, 951,920 events, `days=365`, UTC, median of five, old and new code run one after the
other on a 20-core host that was busy with other work (load average 18):

| Part of the request | Before | After |
|---|---|---|
| Rain flag | 2.50 s | 0.03 s |
| Camera heartbeats | 1.55 s | 0.58 s |
| `vision.` events | 0.41 s | 0.07 s |
| Vehicles present | 0.03 s | 0.03 s |
| Analytics and the rest | 1.26 s | 0.55 s |
| **Total** | **5.60 s** | **1.25 s** |

The target was 1.5 s. Totals move with the load: other back-to-back runs gave 6.56 s and 1.64 s (load 14), and
the new code alone 1.78 s (load 24). The figure has not been taken on an idle host. The triggers cost about 30 µs of
CPU on an ingest of about 400 µs for a weather observation, and about 11 µs per weather observation deleted.

**Consequences.** One extra write per weather observation that carries the flag. About 35,000 small rows per year of
data. Core's first start after the upgrade holds the write lock while it backfills: 2.6 s for the synthetic year on
the amd64 host. **The backfill time on a Pi or on a larger database is not measured.** While it runs the API still
reads, but a request that writes (signing in is audited) fails if the lock is held for more than 10 s. A failed
retention sweep is logged and retried after a minute, and after five failures in a row core exits and is restarted,
so that a lasting fault cannot leave it storing events while nothing is deleted.

**Not done.** Rollups of anything carrying a zone, track or presence; seasonality or weather in the baselines;
PostgreSQL.

**Cost of reversing.** Low: drop the two triggers, the table and the setting; the events are untouched.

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

### ADR-0017: A storage seam in core, and an experimental PostgreSQL backend behind it
Status: the seam is accepted. The PostgreSQL backend is **experimental**: it ran against one real server (PostgreSQL 16.16
in a local podman container on the same host, 2026-12-16) under the differential tests, the whole test suite and a
synthetic one-year soak below, and nothing about it is `proven`: the timings are from a machine that was not idle, and
there is no multi-host, failover or concurrent-load run.

**Context.** ADR-0003 says to move to PostgreSQL when concurrent writers or long-range queries need it. The coupling to
SQLite was deep: about 60 statements in SQLite's dialect (`?` placeholders, `INSERT OR REPLACE`, `BEGIN IMMEDIATE` as the
write lock for the audit chain and command queue, partial indexes, `AUTOINCREMENT`, `PRAGMA`, `SUM(bool)`, `json_extract`,
`rowid`), two triggers that keep the rain rollup in step with deletion (ADR-0015), and `CoreService.db` read directly by
the API, the scripts and about 90 lines of tests.

**Decision.**
1. `signalweave_core/storage.py` owns what is engine-specific and not a query: opening, journal pragmas, schema creation,
   which errors are the store's fault and not the event's (`transient_errors`, `is_fault`), the size of the store, scrubbing deleted rows from the
   journal, and a few SQL fragments (JSON access, the write lock, upserts). `CoreService` keeps `db` for the queries.
   The SQLite path keeps its statements; the only changes are `SUM(node_id=?)` written as `SUM(CASE WHEN ...)`, `INSERT OR
   REPLACE INTO settings` and `INSERT OR IGNORE INTO events` taken from the storage, and `max(ts, ...)` qualified. They
   return the same rows.
2. `signalweave_core/storage_pg.py` is the PostgreSQL backend. It is chosen only by a `postgres://` or `postgresql://`
   address in `SW_DB_PATH` (URL form only; the password comes from `PGPASSWORD` or a password file, never from the
   address, which could be logged), and only if psycopg 3 is installed: the optional extra `pg` (`psycopg[binary]`). Without
   the driver the address is refused with `StorageNotSupported`. It is not in the image, the hash-pinned lock files or any
   compose file. No network call is made unless the operator points the address at a server. It logs a warning on open.
3. *Queries* stay in SQLite's dialect, with `?` rewritten to `%s`; where PostgreSQL differs the storage supplies the
   fragment: `json_extract` becomes `body::jsonb #>> '{a,b}'` (text) or `#>` (value), `INSERT OR IGNORE` becomes `ON CONFLICT
   DO NOTHING`, `LIKE` becomes `ILIKE` (SQLite's is case-insensitive too), `max()` becomes `GREATEST()`. The adapter mimics
   what core relies on from sqlite3: a transaction opens before the first INSERT/UPDATE/DELETE, `with connection` commits or
   rolls back, reads outside a transaction hold nothing open.
4. *Text order.* Every text column that is compared or ordered is `COLLATE "C"`, so that timestamps, event types and the
   prefix ranges of `events()` sort bytewise as in SQLite, whatever locale the server has.
5. *Arrival order.* `events` has a `rowid BIGSERIAL` column. Core orders node reports by arrival (ADR-0016), and the column has
   the name SQLite gives its own, so those statements are unchanged. Inserting 12 values leaves it to its default.
6. *Rollup triggers (ADR-0015).* Two row triggers (`AFTER INSERT`, `AFTER DELETE ON events`) call plpgsql functions that add
   to and subtract from the 15-minute bucket and delete the row at zero, in the same transaction. `sw_rain_flag(body)` gives 1
   or 0 as Python's `bool` would, and NULL for a missing flag or a body that is not readable JSON, so that no body can make an
   insert, delete or the backfill fail. Concurrent inserts into one bucket use `ON CONFLICT DO UPDATE`.
7. *Write lock.* `BEGIN IMMEDIATE` becomes `pg_advisory_xact_lock` on one number per kind of writer (schema, audit chain,
   command queue, backfill), held to the end of the transaction, with `lock_timeout` 10 s as SQLite's busy timeout. The audit
   hash chain cannot fork across processes (tested with four connections writing at once). `verify_rollups` reads both sides
   in one `REPEATABLE READ` snapshot.
8. *Retry.* `transient_errors` is `psycopg.OperationalError`: lost connection, disk full, lock wait, deadlock, serialization
   failure. Ingest does not acknowledge those, as with SQLite. *Amended 2026-12-22:* damage is not acknowledged either.
   `is_fault` adds `psycopg.InternalError` (damaged table or index, read-only standby), a missing table and a
   refused permission; for SQLite, `DatabaseError` itself (`SQLITE_CORRUPT`, `SQLITE_NOTADB`) and out of memory. Before
   that core rejected and acknowledged a valid event it could not store, and the edge erased the only copy. Errors that
   an event can cause (a value that cannot be bound, breaks a constraint or is over a size limit) are still
   rejected and acknowledged. A connection the server drops is replaced at the
   next statement outside a transaction (2026-12-16 audit; before that every call raised until core was restarted); the
   transaction that was open on it fails and is not acknowledged. A malformed address is reported without the address
   (libpq echoed it whole, password included).
9. *Size.* `pg_database_size(current_database())`: the whole database, not only core's tables.
10. *Deletion.* **Weaker than SQLite, and this is the main reason to keep SQLite for sites that make erasure promises.**
    SQLite runs `secure_delete` and truncates the WAL, so a deleted row is overwritten, with two limits. *Index keys:* SQLite can
    leave a copy of a key (event, node or sensor id, type, time) in unused space of an index page it has rearranged. Tests have
    found such ids after a delete, before and after the change of 2026-12-22, and never an event body. *A WAL in use:* while another
    process checkpoints or a reader stays open, the WAL cannot be truncated and holds the deleted rows. Range deletion and the
    retention sweep then wait up to 10 s, log a warning, report the deletion as done, and try again in the background for about an
    hour, as long as the process runs; the hourly sweep tries again too. On PostgreSQL a delete leaves a dead
    tuple until `VACUUM`, which core runs on its tables after retention sweeps, range deletions and consent withdrawals; VACUUM frees
    the space but does not overwrite it. Old row images also stay in write-ahead log segments, replicas, base backups and
    in the server's logs, where core cannot reach them. The retention, deletion and withdrawal answers are the same
    (tested); that the data is *physically gone* is not promised.
11. The edge spool, the auth store and the lab consent store stay SQLite, whatever core uses.

**Verified.** `tests/test_postgres.py` ingests the same two simulated days (about 10,000 events, two nodes) into an in-memory
SQLite core and a PostgreSQL core and requires identical answers from every query method (events with each filter, rain per
bucket, rain flags, camera health, vehicles present, sensor and node status, storage statistics), identical rollup tables
and audit logs (including the hash chain, as time is passed in), the same after a range deletion, a retention sweep and a
delete-all, rain flags of every JSON type and bodies that are not JSON, consent withdrawal, the command queue,
node-conflict detection, concurrent audit writers, a dropped connection, two cores opening one database, and the same column
names. They need `SW_TEST_PG_DSN` and are skipped without it (`tests/postgres_run.sh` starts a server from a local podman
image with `--pull=never`). CI's `postgres` job starts a PostgreSQL 16 server and runs `test_postgres.py` and the whole suite on it. Run only on amd64, PostgreSQL 16.16,
psycopg 3.3, with one client.

*Whole suite (2026-12-16, round 3).* `SW_TEST_DB=postgresql://...` makes `tests/conftest.py` give every `CoreService` that a
test builds on `:memory:` a database of its own on that server (one per path for a file path, dropped at the end); nothing
changes without the variable. The whole suite was run on SQLite (685 passed, 9 skipped: the 8 PostgreSQL tests without
`SW_TEST_PG_DSN`, and the vision test without a model) and on PostgreSQL 16.16 (684 passed, 10 skipped: the 8 tests of
`test_postgres.py`, which compare the two backends and carry `sqlite_only`, the vision test, and one test that builds an old
SQLite file by hand); `test_postgres.py` itself, with `SW_TEST_PG_DSN`, 8 passed. The first run on PostgreSQL failed 60 tests; the causes were all in test and simulation code
that spoke SQLite (`PRAGMA synchronous`, `PRAGMA table_info`, `BEGIN IMMEDIATE`, `json_extract` written into tests), now
behind `CoreService.throwaway_data`, `storage.begin_write` and `storage.jtext`; the API routes of `tests/test_api.py` ran
on PostgreSQL. One backend defect was found by the soak, not the suite: `VACUUM` after a sweep used parallel workers, which
need shared memory, and in a container with the default 64 MB `/dev/shm` the sweep of a year failed with `DiskFull`. VACUUM
now runs with `max_parallel_maintenance_workers = 0`.

*Soak (`scripts/soak_backends.py --days 365`, 2026-12-16, one host, PostgreSQL 16.16 in podman with the default shm size).*
The same 951,920 synthetic events went into SQLite and PostgreSQL. No drift in: the event count, eleven query results
(newest events, vision events, rain buckets, rain observations, camera health, vehicles present, sensor status,
`latest_ts`), the whole body of `/api/summary`, the event and rollup tables, a retention sweep that removed 477,264 events, a
range deletion, a second sweep that removed 474,176 and pruned the audit log, the audit records after each step, and
`verify_audit` and `verify_rollups` on both. Audit hashes cannot be compared across the two runs because the API's
audited sign-in uses the wall clock, so each chain is verified by itself (the hash chain with equal clocks is compared in
`tests/test_postgres.py`). Timings, seconds, SQLite / PostgreSQL, load average 2.3 at the start and up to 6.5 at the
end, so **not an idle machine**: load of the year 15.8 / 26.8; `verify_rollups` 1.5 / 6.3; the query set 1.1 / 3.0;
`/api/summary` for 365 days 0.93 / 1.77; retention sweep 3.2 / 12.8 and 3.7 / 13.8; range deletion 0.07 / 0.23. Size after
the sweeps: SQLite file 784 MB (a delete frees pages but does not shrink the file), PostgreSQL 156 MB. The PostgreSQL
numbers include a local socket to a container and a Python round trip per call; they say PostgreSQL is not faster here, not
how it would behave on a server.

**Not done.** Any timing on an idle machine or on a separate server (the JSON queries cast text to `jsonb` per row, and an
expression index or a `jsonb` column may be needed at scale); other PostgreSQL versions than 16.16 (14, 15, 17 and later);
a PostgreSQL on another host or over the network; TLS to the server; concurrency under load (the suite and the soak use
one core connection at a time apart from the few tests that open two); a soak longer than one synthetic year, or with
live ingest during the deletion; reconnecting; pooling; TLS beyond what libpq takes from the address
and environment; PostgreSQL 13 and older (the trigger uses `CREATE OR REPLACE TRIGGER`, 14+); a migration of an existing SQLite
database (replay events through `CoreService.replay` instead); compose files, image, hash-pinned install and the
two-host and Pi scripts, which still assume SQLite (`scripts/bench_summary.py`, `simulations` and `scripts/pi_*.py` open
SQLite files directly); the dashboard was not run against it in a browser (`tests/dashboard_smoke.py`; the API routes ran under the test suite); a NUL character inside an event body makes the
JSON queries of this backend fail where SQLite's do not (such a body cannot pass validation).

**Cost of reversing.** Low: a second module and a handful of fragments. SQLite never depends on it.

### ADR-0018: The needs-attention list is derived by core and its state is stored in core's database
Status: accepted (W1 of research/MARKET-AND-UX.md).

**Context.** Operators read logs to learn what is wrong. A list has to name each problem the same way every time, hold
back a problem that is only a blip, and not show a node's sensors as separate problems when the node is down.

**Decision.**
1. Causes are a closed list (`ATTENTION_CAUSES`) derived from events core already stores. No new event type or metadata
   key, so no envelope change. The text is fixed per cause; no event value is copied into it.
2. An issue id is a hash of node, sensor and cause, so it is the same on every poll and after a restart.
3. Raised issues and ignores are rows in `attention_issues` and `attention_ignored` (SQLite, and the experimental
   PostgreSQL schema). Raising looks at how long the condition has lasted in the data (`since`); clearing waits for the
   condition to be absent for a hold time, measured with `seconds_since` against core's own clock, which the tests inject.
   The API and core both run the same evaluation; it writes only when something changes.
4. Suppression (node offline hides its sensors' items) is applied when the list is built, not stored, so the sensors'
   own state keeps being tracked. A silent node that core is deferring for a far-future clock shows `clock_suspect` as
   its one primary item (its stored `node_offline` is merged into it); `node_offline` shows again when the deferral
   records are older than `clock_window_s` (15 minutes; core notes a far-future clock every 5 minutes, and a node with
   an event stored since the record, by `rowid`, is not listed).
5. Time bases: order is arrival at core (`rowid`), never an event timestamp; durations are on core's receipt clock
   (`received_at`, audit `at`, the stored times of the list) against the list's `now` (`attention.reference`). An event
   timestamp is read nowhere in `attention.py`. `tests/test_attention_fuzz.py` compares the list with an independent
   reference after every step of random scenarios; `scripts/attention_mutants.py` shows it catches its broken variants.
6. Absence of evidence is never evidence of recovery (rules in the `attention.py` docstring). A silence item ends only
   when the node or sensor has sent something that arrived after it was raised (its stored witness, an arrival number);
   a gap or restart of core delays raising, never clearing; after one the list says `checking` until every node has
   reported or a full silence window has been observed; a step of core's clock moves the stored times with it.
   Several nodes silent together are one `ingest_silent` item (the cause is probably the server), with the nodes
   counted under it. These are costly to reverse only in the cause name; the thresholds are judgement.

**Costly to reverse.** The ids (clients may keep an ignore by id) and the cause names (shown in the API). The times, the
backlog limit and the wording are not: they can change without a migration.

**Consequences.** `GET /api/attention` writes to the database when an issue changes state, so a read-only database
copy needs the same evaluation to run elsewhere. Cost on a synthetic year (about 950,000 events) is about 12 ms; see
BACKLOG.md.

### ADR-0019: Maintenance is a view over the needs-attention list, not a state of it
Status: accepted (W4 of research/MARKET-AND-UX.md).

**Context.** An operator who unplugs a node on purpose gets an alert storm, and a way to silence it must not leave the
list wrong afterwards (a failure that began during the work and went on after it).

**Decision.**
1. A maintenance row (`attention_maintenance`: node, sensor or "", actor, set time, end time) is applied only when the
   list is built (`report`) and when the "server item" and "checking" inputs are collected (`conditions`). The stored
   issues, their hold and their clearing are never changed by it, so what still stands at the end is shown at once with
   its real `first_seen`, and a sensor that is still failing is raised as usual. This is why it is distinct from ignore,
   which is a mark on one stored issue and is dropped when that issue clears.
2. The end time is a stored time fact in the one table of `attention.py`: moved by `_rebase` on a step back of core's
   clock, left alone by a forward gap (its time is up), read only through `_maintained`; a stored end further ahead than
   the longest maintenance is not on.
3. Bounds: 15 minutes (`stale_after_s`), 24 hours (an operator can see through a day; setting again is audited), default
   4 hours. Judgement, not measured.
4. `node_conflict`, `clock_suspect`, `server_clock` and `ingest_silent` are never held back.

**Consequences.** Reversible: drop the table and the view code. Nothing is added to the event schema or the privacy
rules; the audit has two new record kinds.

### ADR-0020: A revert is a new command; what stops an old command being replayed
Accepted (2026-12-18, W9). Builds on ADR-0010 and changes none of its controls.

**Per-node results.** The result of a push for a node is what that node answered, shown in fixed words from a
closed list (`PUSH_RESULTS` in `signalweave_events/commands.py`): applied, refused by the node (with the node's
own closed reason: invalid_setting, unsupported, expired, failed, or core's: no_key, too_large), no answer yet (pending), timed
out (expired before any answer), replaced (a later "off" went first, ADR-0010). No new event key: it is the existing `node.command` answer. A node that
did not apply shows through the existing `push_refused` item of the needs-attention list and nothing new: a
refused command raises it, an expired one raises it only while the node reports settings pushes off. A node that
is merely offline shows "no answer yet", then "timed out", and raises nothing.

**Why an old command cannot be replayed.** Three independent things, none of which this ADR relaxes: (1) the node
keeps the highest sequence number it applied and refuses any command whose number is not higher (a repeat of the
newest one gets the stored answer, no second application); (2) every command expires (default 1 h, at most 24 h,
judged on the node's wall clock), and the expiry is under the HMAC, so a captured command stops working when
it expires and cannot be given a later expiry; (3) the MAC covers the node, so another node refuses it. Sequence
numbers rise with every command and with the clock (`max(last + 1, now)`), so wiping core's database cannot
make the node refuse later commands, nor make an old number valid again. A queue holds at most 5 unanswered
commands per node, so the window in which a command can be republished is not lengthened.

**Why a revert is a new command.** Replaying the command that came before would be refused by (1) and, if it
were allowed, would open the very hole above. A revert is therefore queued like any push: a fresh sequence number,
a fresh expiry, a fresh signature, an audit record `node.command.queued` naming the sequence number it undoes
(`reverts`) and its own `node.command.result`. Its settings are the values the node had before the push: its last
report, overlaid with its own applied commands that the report may not show yet (lines: not if the command had run out before that report,
ADR-0038 item 10). A command still waiting is
never overlaid: it may be refused or expire, so a push queued while an earlier one on the same sensors waits has no
`previous` and cannot be reverted (`previous`, captured when the push is queued and kept with the command: adapter on/off, or the camera's property
zones as last reported; never a mask). Revert goes through the same validation, the same admin-only route and the
same per-node results, so a node that was offline when the revert was sent shows "no answer yet" and then "timed out".
**Stale reverts are refused** (409, fixed texts in `REVERT_REFUSALS`): only a push the node applied can be
reverted, only once, only while no newer pending or applied command touches the same sensors (otherwise the revert would
silently undo a later change), and only if the previous value was known (a sensor the node never reported, or a camera
with no zones, has none). Revert is not automatic: no rule reverts a push because a node looks unhealthy; an admin chooses.

**Cost of reversing.** Low: one table (`node_command_meta`, created if missing; no migration) and two routes
(`POST /api/nodes/{node}/settings/revert`, `GET /api/pushes`). The wire protocol is unchanged.

### ADR-0021: The zone editor's detection overlay and suggested zones read a sidecar of the preview frame, not the event store
Accepted (2026-12-18, W10, experimental). Builds on the preview frame (docs/PRIVACY.md) and changes no control of ADR-0010.

**Why not the stored events.** Stored `vision.*` events carry a zone, a random per-visit track id, a direction and a dwell
time. They hold no position, box or path, so neither "boxes for the latest detections" nor "where tracks start and stop"
can be read from them. Adding positions to events would put movement paths into the store (retention 90 days, export,
Home Assistant): not done. Instead the camera adapter, when `preview_path` is set, writes one more small file beside the
frame, `<preview_path>.tracks.json`, replaced atomically with each frame, mode 0640, removed when the camera closes or is
switched off (the same opt-in and lifetime as the frame). It holds only numbers and a class from a closed list:
(1) the boxes of the latest frame's detections (`person|vehicle|animal|package|motion`, four numbers in 0..1; a box that
touches a privacy mask or a masked zone (`masked_zones`) is left out; at most 50); (2) three 16x12 grids of counts for tracks that were confirmed:
where they started, where they stopped, and seconds spent standing still. No id, category, colour, time of day, path or
image. Counts are kept in hourly buckets in the adapter's memory for at most 72 hours and are lost on restart; cells under a
mask count nothing. Ages use the clock passed to the adapter (`seconds_since`): a step back starts a new bucket, a long
gap drops the old ones. A grid cell that a privacy mask or a masked zone touches counts nothing, and loses what it
holds if the zones change so that it is touched; so no suggestion is made from activity there. A camera that is not told
which zones are masked (an isolated plugin) counts nothing and writes no box.

**What the server does.** Both routes (`GET /api/preview/detections`, `GET /api/zones/suggestions`, operators) sit
behind the same guard as `/api/preview`: no fresh frame, no answer. The file is untrusted input: size limit, strict
shape, unknown classes and out-of-range numbers dropped, extra fields never passed on. The suggestion is a heuristic
(`signalweave_core/suggest.py`): score cells, keep the hot ones, join neighbours, take a bounding rectangle, skip big ones
and ones on an existing zone; at most 3, fixed reason text, no accuracy claim. Nothing is stored in core: no table,
no cache, no audit record. The dashboard draws boxes and dashed outlines with `textContent` and SVG attributes
only; an operator accepts a suggestion into the editor (still sent as an ordinary zone push) or discards it.

**Limits (not measured).** The cell size, thresholds and 72 hours are guesses checked only against synthetic tracks. A real
camera, a moving camera, one person standing in a doorway all day, a car parked for days: untried. It works for one camera
(`/api/preview` is one frame). Counts do not survive a restart, so a fresh adapter suggests nothing for a while. The
sidecar sits on disk next to the frame; it is as sensitive as the frame's counts of where people stand.

**Cost of reversing.** Low: delete the sidecar write in `camera.py` and the two routes; nothing is in a database.

### ADR-0022: The privacy surface: levels, expiring consent and forget, all kept in core
Status: accepted (W7 of research/MARKET-AND-UX.md; privacy-consent-2, -3, -4, -6). Experimental.

**Context.** An owner should be able to read what the install keeps, shorten it, put an end date on collection about
people or places, and delete by range, sensor or zone, without a new store of personal data and without a remote command
that could start collection (ADR-0010).

**Decision.**
1. *Statement.* `GET /api/privacy` (any role) builds fixed sentences from the real retention days, the profile and the
   consent records. No free text reaches a sentence: numbers, node and sensor ids (label-shaped, checked against what the
   node reported) and times only.
2. *Levels.* A closed list (`minimal`, `standard`, `extended`) of concrete day tables in `privacy_surface.LEVELS`; standard
   is the default table. Setting one calls `set_retention` (so it is audited as `retention.changed`, plus `retention.level`)
   and takes effect at the next sweep. Nothing is restored: a sweep deletes, a later longer level only keeps what remains.
   A hand-edited table reads as `custom`.
   One rule covers the level and the days set directly (`PUT /api/retention`): a change that keeps any category for less
   time needs a dry run, then `confirm`, `expect` (its count) and `as_of` (when it was counted, at most 15 minutes ago).
   The server counts again as of that moment, under the write lock, and refuses (409) a count that differs, is older or comes
   without `as_of`. Counting for the current time instead would refuse nearly always on a busy database, because events cross
   the age limit all the time. The preview counts events and audit records. `signalweave_init.py --retention` runs on the server's own host and applies its days without asking.
3. *Consent.* A deadline of 30, 90 or 365 days per (node, sensor), in the `settings` table under `consents`. Only a stop
   exists as a command: when the deadline passes, `consent_sweep` (in core's loop) marks it expired for good and queues the
   existing settings command that turns that adapter off, retried after 10 minutes, then 20, 40 and so on up to 6 hours, until the node reports it applied; after 8 failed
   commands core stops asking and the dashboard says the node did not accept the stop (core still stores nothing).
   Renewal is an explicit admin action and never turns anything on; the admin's ordinary adapter switch does that, so the
   new direction stays a deliberate act. Core cannot make a node stop that has pushes off or is offline; it says "stop
   sent, waiting" and the needs-attention list still shows the node. Renewing or clearing a deadline closes a stop that
   is still pending (as `expired`), so it is never published again; a copy the node already holds may still be applied
   and leaves the sensor off until an admin switches it on.
   *Core-side gate.* The stop is only a request to the node, so core also enforces the deadline itself: ingest refuses
   (`rejected`, so the sender drops it; audit `reject.consent_ended`, one note an hour per sensor) every event from a
   (node, sensor) whose consent is expired, or whose deadline is not after the later of the receipt time and the
   latest time the consent clock has seen. The event's own stamp is not trusted, so a spooled backlog or a forged old
   stamp arriving after the deadline is refused too, and data collected before the deadline but delivered after it
   is lost: that is the safe side. Operating records (`OPERATING_TYPES`: health, node status, adapter and zone lists,
   command results) are still stored, so the stop can be confirmed and monitoring sees the node. What a camera says of its
   own view (`sensor.view`, ADR-0035) is none of them, because it is made from the picture: it is refused, and Forget removes it. It works without the
   node's cooperation and without the sweep having run; it is the only thing core can do about a node that never obeys.
   It is not a hardware claim: the node keeps its sensor running until the stop is applied.
4. *Consent clock.* Judged by the wall clock but never earlier than the latest time seen (`consent_seen`), which moves at
   once by steps of up to 7 days and, after a longer jump, only once a second reading follows within 7 days: a clock set back cannot revive or stretch a consent, a clock set forward ends it early
   (the safe side), and one wild reading cannot hold the clock in the future for good. Expiry is a latch (state
   `expired`), so no later reading un-expires it.
   A grant or renewal is refused while the reading is unconfirmed (a step over 7 days not yet followed by a second
   reading), so a deadline is never built on a wild time. The very first reading of a new install has nothing to be
   compared with, so it is treated the same way: only a candidate until a second reading follows within 7 days (the
   Admin tab loading is one, so an admin sees at most one "try again in a minute"). A deadline is counted from the
   wall-clock reading of the grant itself, never from a higher stored reading, so a forward step that the clock then
   undid cannot lengthen it; a stored reading ahead of the wall clock can only shorten it. What remains: a clock that is
   wrong and stays wrong the same way across two readings (or a glitch of up to 7 days at the very moment of the grant)
   still moves the deadline by that error, as core has no second source of time; the guarantee is "never longer than
   the clock says, and never built on an unconfirmed reading", not "true time". An expired consent whose sensor reports a state other than disabled after its stop
   was applied is stopped again (audited as `consent.restarted`); only a renewal keeps it running.
5. *Forget.* One request counts (changes nothing, not even the audit log); a second with `confirm: "forget"` and the
   counted number deletes inside one transaction and refuses with 409 if the count has moved. Filters: time range,
   sensor id, zone, at least one. A range matches an event by its own time or by the time core received it (a node
   with a wrong clock cannot escape it). Audit-stage events, `audit.*` events and the operating records
   (`sensor.health`, `node.status`, `sensor.adapter`, `sensor.zones`, `node.command`; no data about people, and
   monitoring and the sensor lists read them) are never deleted by it; the audit log records
   `privacy.forgotten` with the filter (`true` for a name that is not one of this install) and the count. The existing `/api/delete` stays.

**Not built.** The login-free notice page (the owner decided on 2026-12-29 that there is none) and the first-run all-off
screen (privacy-consent-5, -7: owner decision). Core
does not know which sensors "need" consent; the dashboard suggests a deadline for gps, wifi, ble, presence and camera
sensors and lets an admin set one on any known sensor.

**Consequences.** Reversible: the new records live in `settings` and the audit log; no schema or envelope change.

**Amendment (one commit, confirmed level changes).** Every privacy-surface mutation (consent grant, renewal, clear,
expiry, restart and stop notes, retention level, forget) writes its audit record inside the same transaction as the change
(`CoreService._audit_row`, called between `begin_write` and the one commit); a failed insert rolls the change back, so a
change cannot exist without its record, and a crash between the two cannot happen. A renewal or clear also closes a
waiting stop command inside that transaction. Lowering the retention level (any category keeps data for fewer days)
shows, first, what the next sweep would delete (`level_preview`, counted by the sweep's own rule `_sweep_where`, beyond
what the current level would delete anyway) and needs `confirm: "level"` plus `expect` equal to that count, answering 409 if
it moved; raising it needs neither. Honest limits: the count is of a sweep run now, the real sweep runs later and removes
more as data ages; a sweep itself still commits its deletion before its own `retention.sweep` record (it is policy, not a
person's action); a command queued by the expiry sweep is committed before the record of the consent state that points
to it (a crash there leaves a queued stop that the next sweep retries).

**Amendment (review fixes).** The consent view derives `expired` from the clock, so an API-only core (no sweep) never shows
an ended consent as active; the stop is then reported as not yet sent. The forget dry run and result list `not_removed`
(`privacy_surface.NOT_REMOVED`): the camera preview frame and boxes, database backups, operating records and the audit log.

### ADR-0023 — Explicit Pi enrollment and release selection

Accepted (2026-12-21, experimental). An administrator transfers one enrolled node's credentials and
a trusted source tree over host-key-checked SSH. Discovery can suggest a location only. The server CA
and broker address are provisioned independently of advertisements. Keep the signing key and unrelated
accounts on the server. The node has no remote settings key by default.

A user service follows a per-node release symlink. Serialize changes under a local lock and validate
the selected interpreter, source digest and policy before starting. The digest checks accidental damage.
Trust rests on the administrator, checkout, SSH channel and local account. Keep the instance counter,
spool and policy across releases. Switching back requires compatibility with those files. Operators
verify delivery separately because the edge must be able to start while disconnected.

### ADR-0024: Forgetting a node hides it until it speaks

Accepted (2026-12-22, experimental). An admin may forget a node that core has not heard for the silence window
(15 minutes). It leaves the needs-attention list, the node, sensor, adapter and zone views and what is derived from
them. Its stored events, audit records and settings history stay; its attention, ignore and maintenance rows are
dropped.

**Coming back.** The only state is one row, and core deletes it when anything arrives from the node: stored,
redelivered, deferred, rate limited or rejected (where the transport vouches for the sender). No clock, age or row
number is involved, so a restart or a clock step cannot keep a live node hidden. After an event is stored core looks
again; on PostgreSQL that second look waits for the attention lock, because a forget that began before the insert
committed may not have seen it, and its own row is not visible until it commits (SQLite runs one writer at a time).
The cost: on PostgreSQL every stored event waits for that lock, so ingest queues behind attention writes (not measured;
the backend is experimental).

**Counts.** A forgotten camera's open outage ends when it was forgotten, not at its last report: the days it was down
stay incomplete, and the days after are not held against the counts.

**Not revocation.** The node's broker account still works. Revoking is a separate step on the server
(`scripts/init_secrets.py <secrets> --revoke <node>`), because the API holds no broker secrets.

**Cost of reversing.** Low: drop the table and the three routes.

### ADR-0025: A store that fails is reported, and stops neither the edge nor the dashboard

Accepted (2026-12-22, experimental: tested with limits on file size and pages and with damaged files, not on a full
file system or on a Pi).

**Edge.** The spool is the promise that a reading is not lost, so its failure used to end the process, which lost every
later reading and started a crash loop. Now the edge holds new events in memory, bounded by number and bytes, publishes
them from there, and writes them to the file when it takes writes again. The oldest is dropped first, as in the file.
A damaged file is renamed with its journal, never deleted: it may be the only copy of undelivered readings. The two stay
a pair, because the file alone can look whole while events are only in the journal: the file is first named
`<spool>.damaged-<n>-part`, then its journal follows, then the file gets its last name. While a `-part` exists no new spool is
started, so after a failed rename or a kill in between the edge knows which journal belongs to it and goes on. No rename replaces a file:
if an older version has used the number meanwhile, the unfinished set gets a free one. The edge
does not try to read them out, because a half-readable database can also give wrong rows. It looks at the whole file at
the start (about a second for 100,000 events), and a single row that is no event of this node any more counts as damage:
it can never be confirmed, and the rows behind it would wait for ever. A file that cannot be read is given nothing new
until it can. The price of keeping the files is that they hold readings that no retention, sweep or withdrawal reaches
(docs/PRIVACY.md), so they are deleted after 30 days (the amendment below). Rejected: a second spool elsewhere (the same
disk, usually), and waiting for space (the sensors would go unread).

**Amendment, 2026-12-29, decided by the owner: a damaged spool that was set aside is deleted after 30 days**
(`signalweave_edge/aside.py`, experimental: tested on temporary files with a simulated clock, not on a Pi). Only the
node's own names, never the live spool, a link, or a set that is not finished (`-part`). The age is not taken from the
clock or from the file's times: a Pi's clock can be wrong, and a file's times say when it was written, not when it was set
aside. The node adds up, in `<spool>.aside`, the monotonic time it runs and, from one start to the next, what the clock
says, at most a day. So a wrong clock adds at most a day for each start, and the price is that a node that is off keeps
the files longer than 30 calendar days. Rejected: the clock alone (one jump ahead deletes everything), and trusting it when the
system says it is synchronised (differs between systems and containers). The counts do not change: `spool_damaged` counts
files that were set aside, and `events_lost` never counted what was in them.

**The count of losses** is kept apart from the spool, in a small file of a fixed size that is written over itself: it has
to outlive a damaged spool, and a full disk refuses new blocks. It is a total since the install, so that a lost or late
report loses nothing: core shows what the total rose by. The file names the install (ADR-0016) it counts for, so a cloned
disk with a new number starts from zero.

**When the note ends.** 7 days after the last rise, on core's receipt clock. If that clock is set by more than a minute while core
runs, the times core noted since it started move with it. It is not tied to the backlog, which clears
exactly when the loss is final, or to a restart. There is no button to dismiss it: that would be a new state with a new
right, and nothing asked for it.

**Server.** Core tells the API through a row in `settings`; on a full disk, where that row cannot be written, the API's
own write fails and says the same. While the fault stands the needs-attention list is not evaluated: the time then is a
gap, for which the existing rules apply unchanged. `server_storage` is an advisory and not a cause of that list, because
the list cannot store a new item when the store is what fails. It is the only advisory with severity `error`, and the
only new one a viewer sees: it has no number and explains why everything else on the page is old.

A request that fails for the store is answered with 503. It does not say that nothing was done, because a deletion can be
stored and only its clean-up fail. Without a session the answer does not name the storage: a notice for people who are
not signed in was an open question; the owner decided on 2026-12-29 that they are not told, and that there is no notice
page. An SQL error that is a fault of the software stays a 500.

**Sizes.** `used_bytes` is the file less its free pages. The limit is about that: only it answers to retention. The
file is not shrunk (no `VACUUM`: it needs as much free space again, and holds the write lock).

**Cost of reversing.** Low. The keys in `node.status` are additions; an older core rejects them, so core goes first.

### ADR-0026: A schema marker in core's database, and going back without losing confirmed events

Accepted (2026-12-22, experimental). Core's database carries `schema_version` in its `settings` table (both backends). Code
reads it before it changes anything and refuses a higher or unreadable number. No marker means version 1, the schema of 78a4267, and
the first open writes it. The number goes up only with a change after which older code must not open the database; a table
or index that older code can ignore does not raise it. The accounts database has no marker: the snapshot tool checks its columns.

**An upgrade** (`scripts/server_upkeep.py`) stops core and the API, takes a snapshot, and starts another image. A node erases an
event once core confirms it, so from the first confirmation by the new version the snapshot alone is not a way back. Rejected: holding
back confirmations until the new version is judged healthy, because it needs the cooperation of the version that may be broken.
Instead the version that is left behind is not trusted, and the old version's own snapshot tool decides: if it accepts the live
database, that stays. If not, the snapshot is restored and every event that only the replaced database has goes through the old core's
ingest with its first receipt time. Ingest and not a copy of rows, so that a consent withdrawal among them erases again and the
privacy rules of the old version hold. Four columns of `events` are read (`node_id`, `event_id`, `received_at`, `body`), so they must
keep their names and meaning in every schema, or going back across that change does not work. Settings, commands and
audit records of the replaced database are not merged; its deletions and consent changes are listed for a person. One setting is the
exception: `retention_days`, for each category the longer of the two. Core sweeps when it starts, so the snapshot's older, shorter
setting would delete events that were just carried over before a person could change it. A shorter one is listed and not applied:
going back never deletes by itself.

**The tool in the image.** The snapshot tool knows the tables of its version, so each image carries its own; an image from before
that gets the source tree's.

**Cost of reversing.** Low: the marker is one row that older code ignores.

### ADR-0027: Saved alert rules are a setting, and an alert is computed, not stored

Accepted (2026-12-22, experimental).

**Context.** Alerts were one threshold for system problems, kept in a browser tab and lost at every reload, and they
worked only on the Overview. The work plan asks for rules that stay, that cover activity ("vehicle entered, Porch, 22:00 to
06:00, weekdays"), and for a list of what matched while nobody was looking. A log of matches would be a second store of
who moved where, with a retention, a deletion and an export of its own.

**Decision.**
1. *The rules are one row of `settings`* (`alert_rules`, JSON: at most 20 rules and the quiet hours), not a table. They
   are small, are read whole, and are then in every backup and on both backends with no migration. A change is read,
   checked and written under the audit lock with its audit record in the same commit (`alert.rule_added`, `_changed`,
   `_removed`, `alert.quiet_changed`), as retention is.
2. *A rule has no free text.* It holds members of fixed lists, numbers, and the name of a zone that a sensor reports. It
   covers system problems at a level, or one registered type of activity (`vision.`, `contact.`, `presence.`: the
   others are sent all the time and would always match). Its id is random: a gap in running numbers would tell a viewer
   that there is a rule they cannot see.
3. *Nothing is stored about a match.* `GET /api/alerts` and `/api/alerts/history` apply the rules as they are now to the
   events, the needs-attention list and the audit log. Deleting, forgetting or expiring an event therefore removes its
   alert with no code for it. The price: changing a rule changes its history, and the history covers time before the rule.
4. *Times.* An event matches by its own time on a clock in the site's zone; hours after midnight belong to the day the
   range began; the start is inside, the end is not. An hour that comes twice matches twice, one that is skipped never.
   What is NEW is decided by receipt (within the rule's cooldown), so an event that was held by the edge still raises a
   banner, up to 24 hours after it happened; an older one is only in the history. A receipt ahead of core's clock is
   not new, so setting that clock back repeats nothing.
5. *The page decides when a banner is due*: one per rule and cooldown, by a clock that only runs forward. It remembers what
   it has shown in memory only, so a reload shows again what is inside the cooldown. It asks every 10 seconds on every view.
6. *System problems* come from the needs-attention list with its ignores and maintenance applied. The poll reads what
   core's evaluation stored and evaluates by itself only when that is over a minute old, so that a dead core still
   raises an alert and a poll normally writes nothing. While the server's store fails it evaluates nothing (ADR-0025). The list forgets a problem once it is over, so the history reads
   earlier sensor faults and silences back from the stored reports, with the list's thresholds and wording
   (`signalweave_core/problems.py`). A stretch without reports from any node is one item that says the server may have
   been off; a gap inside a deleted range is not called silence; what maintenance covered is left out. Healthy reports
   expire long before reports of a fault, and what is left would read as long faults and outages. So reading back stops
   where the first of the two, or the audit log, may have expired, and the page says from when on it can tell. After a
   change of the retention settings only what follows the oldest healthy report still stored is trusted.
7. *Viewers* are not told of a rule about an operator-only type. The server never learns which zones are masked, only what
   cameras report, so a rule about a zone that is missing from the newest report (masked, renamed or removed) is hidden
   from viewers with its matches, and operators see that it cannot match. A camera with every zone masked reports none,
   which its hourly description (`sensor.adapter`, sent with the zones at the same time) shows. What a camera saw is
   never taken as a sign that it has a zone: after its reports expire, that would bring a masked zone back. So a camera
   plugin has to implement `describe_zones` for its zones to be used in rules. A sensor that has no zones to report (a
   door contact) keeps its zone for 7 days after its last event, or for as long as short-term data is kept if that is
   less, so masking one takes that long to hide.
   For a viewer a zone belongs to one sensor of one node, so a second camera with the same zone name shows nothing of the
   first. For viewers only the order in which core received the reports counts, not the edge's clock: every rule that
   used the stamps failed for some order of a clock that was set and reports that came late. A zone is shown if every
   stored report of the sensor names it. After one that does not name it, it stays hidden until later reports have named
   it for 2 hours without a pause of over 2 hours and without another that lacks it (`_held`; between two reports at most
   an hour counts, because core's own clock may be set too).
   *Why that is safe.* When core has received a report from after a masking, that report lacks the zone. Whatever comes
   later and names it was made before the masking and is late. For such reports to bring the zone back, they have to
   arrive over 2 hours with no current one among them. But an edge that delivers anything is running, and makes a report
   at every start and every hour, which lacks the zone. So the rule holds as long as a current report gets through within
   2 hours while the edge is delivering. A randomised test (masks, starts, clock steps, outages, delays, any order,
   deletions, expiry) checks it after every arrival. What is left: a connection that for 2 hours lets only old reports through.
   *What is gone.* Zone reports expire by when core received them, not by their stamp, so a mask that was reported with a
   clock at 1970 is not swept. A sensor of which core has every report that ever came is shown at once. Whether that is so
   cannot be read from the events that are left, so every deletion and every sweep that takes a zone report notes, in its
   own transaction, for that sensor the arrival number up to which some are missing (setting `zone_reports_gone`: node,
   sensor, number; over 1000 sensors, one number for all). A report up to that number counts like one that names nothing,
   and a sensor in the list never counts as new again: its zones wait for 2 hours of reports, also after everything was
   deleted. The operators' map uses the same numbers. A store that an older version wrote does not have the list. Core
   makes it at its first start: every sensor it knows, and after any deletion on record all reports up to that moment.
   *Nothing hidden has a part in it.* Whether a report is overdue, or a sensor was there before its first one, is read from
   health reports, which viewers may see, and never from other events: a queued event from a masked zone must not make
   another zone vanish. A second randomised test compares every viewer route with and without the hidden events, which
   arrive at any time, also after outages.
   *Others.* Two installs with the same node and sensor id contradict each other all the time, and what either masks stays
   hidden. A zone is hidden too if health reports show, by either clock, that a report was due and is
   missing, and if the node is forgotten.
   *The price.* A zone that is new, renamed or no longer masked appears to viewers after about 2 hours, with what
   happened in it meanwhile. Operators are shown the newest report by the edge's clock.
   Earlier system problems are read back for a viewer from `sensor.health` alone, as if every `node.status` had expired:
   the times of those are for operators, and the end of a silence is one. The entry then says that no sensor of the node
   was reporting, which is all that these reports show. What stands on the list about a node or the server has no beginning
   for a viewer, for the same reason.
   The same zones decide what a viewer reads on every other route (`allowed` in the API). They are part of the SQL of each
   read, before any limit, and of what a list's cursor is bound to: a mask that comes while a list is open ends that list
   (422, load it again) instead of leaving a gap in it.
   The operators' map and zone editor need the whole set, and soon after a change. A push replaces every zone of a camera,
   so it may only start from a set that is certain: a report settles it if it has the latest stamp, came within 5 minutes
   of it, the node's clock was not ahead in the stored time (by its reports, or by events that core put off), and all that
   came later say the same, shapes included. Else all have to have said the same for 2 hours. Otherwise `/api/zones` marks
   the rows `uncertain`, and the API refuses a push of zones and a walk test for that camera (409), checked in the
   transaction that queues the command. What a revert would put back is taken from the reading that was checked. The
   next report settles it, or 2 hours of them after a wrong clock. What is left:
   a report made with a fast clock while the edge was cut off, that arrives within 5 minutes of its stamp, counts until
   the next one.

**Not in it.** Delivery outside the open dashboard and browser push are owner decisions. No feedback on unusual hours is
stored, and the clock used for gaps stays as built (decided by the owner on 2026-12-29). Of system problems that are over, only faults and silence are listed: a clock warning, a duplicate node or
a refused settings change is listed while it stands.

**Cost.** `scripts/bench_alerts.py --runs 20` on 2026-12-22, SQLite, a simulated 90-day database of 659,615 events, on a
20-core workstation that was busy with other work (load average about 55), so these are not Raspberry Pi figures:

| Request | Median | Middle half |
|---|---|---|
| `/api/alerts`, no rules | 9 ms | 6 to 15 ms |
| `/api/alerts`, 20 rules (the most) | 19 ms | 13 to 25 ms |
| `/api/alerts/history`, 7 days, 20 rules | 165 ms | 112 to 202 ms |
| `/api/alerts/history`, 90 days, 20 rules | 1,983 ms | 1,780 to 2,480 ms |
| Overview's requests, no alert poll | 358 ms | 300 to 435 ms |
| the same with the poll beside them, no rules | 448 ms | 315 to 675 ms |
| the same with the poll beside them, 20 rules | 349 ms | 273 to 493 ms |

The poll's effect on the Overview is smaller than the spread of this machine: the case with 20 rules came out faster than
the one with none. An effect below that spread is not ruled out. The 90-day history is read only on request; most of
its time goes into reading the health reports back.

The table was measured before reading back was made to stop at expired reports. After that change, on a simulated 30-day
database with 20 rules (11 runs, twice, calls into core without the API), the poll took 6 to 7 ms instead of 2 to 3 ms and
the 30-day history 1,100 to 1,140 ms instead of 933 to 996 ms. The 90-day figures were not measured again.

**Cost of reversing.** Low: drop the routes and the settings row. No other data refers to it.

### ADR-0028: Alerts are sent to one address on the site's network, by core, and only what a viewer may see

**Accepted** (2026-12-23), built, experimental: `signalweave_core/delivery.py`, [guide](ALERTS.md). The owner decided that alerts may
leave the dashboard, only to the site's own network and off by default, by HTTP first and mail later, that operators choose the
rules, and that only admins set the address.

**Context.** A saved alert (ADR-0027) is seen only while a dashboard is open. What is sent cannot be recalled: no
retention, deletion or mask reaches a message that has left. And a server that connects to an address somebody typed
can be made to connect to other things.

**Decision.**
1. *One channel: an HTTP POST to one address.* It fits a Home Assistant webhook, Node-RED or a self-hosted ntfy. Two
   formats: `json`, and `text` for a receiver that shows the body as it is (ntfy). An optional token is sent as
   `Authorization: Bearer`. Mail through a server on the network can follow with the same rules.
2. *Core sends, on one worker thread with a database connection of its own.* The dashboard's process never connects to the address;
   its "Send a test" leaves a request in the database that core picks up. The main loop never waits for the thread, so
   a receiver that hangs delays no event.
3. *Only what a viewer may see.* The thread asks `AlertRules.current` as a viewer, so nothing of a masked zone and no
   enrolled device is in it, and it asks again once the connection to the receiver stands, in one database snapshot. No text is kept for a retry: an event
   that is deleted, or a zone that is masked, before the message leaves is not in it. The price is the viewer's wait: activity of a new or
   renamed zone is not sent in its first 2 hours of reports, and may never be, which the guide says.
4. *What a message holds:* for activity the type, the zone names, the count and the time of the latest; for system
   problems how many stand and whether one is an error; whether it is simulated. No node or sensor name (as for Home Assistant),
   no event, track or device id. A message id, the same for an unchanged repeat, lets a receiver drop it.
   ```json
   {"id": "5f0c…", "test": false, "alerts": [
     {"kind": "activity", "type": "vision.vehicle.entered", "zones": ["Porch"], "count": 2,
      "latest": "2026-12-23T21:14:05Z", "simulated": 0},
     {"kind": "system", "count": 1, "error": true, "simulated": 0}]}
   ```
5. *Who may do what.* An admin sets or removes the address, the token and the on/off switch. An operator chooses which
   saved rules are sent. All rules start as not sent. A rule about an enrolled device cannot be chosen. Each change is audited with the host
   and port only.
6. *When.* A chosen rule is due if something arrived since it was last sent and its cooldown is over. A system problem
   is sent when a new one appears, not again while it stands. Everything due goes in one message, at most one in
   30 seconds. Quiet hours hold as for banners; a problem that still stands is sent when they end, activity in them
   stays in the history only. Turning delivery on sends nothing that happened before.
   Quiet hours that were changed still count for the time they were in force (the latest 50 changes).
7. *What is stored,* in rows of `settings` of their own: the address, token, format, switch and chosen rule ids; and, per
   rule, when it was last sent and hashes of the problems that were told, with the result of the last attempt. The
   rules themselves do not change, so going back to an older version loses nothing. The time also marks from where on events are
   unsent; before the first message it is when sending began. "Last sent" is a trace of when a rule matched: one
   time per rule, overwritten, gone with the rule.
8. *Which addresses.* `http` or `https`; no user name in it, no fragment; port 80, 443 or from 1024. The name is resolved
   for every attempt, and every address it gives must be in 10/8, 172.16/12, 192.168/16 or fc00::/7. Loopback, link-local
   and shared (100.64/10, which some VPNs use) addresses are refused, and so are those of the server's own services
   (looked up by their names in the stack; their ports on the host come from the compose file, and are not known if they are bound to 0.0.0.0).
   The connection goes to the address that was checked, while TLS is still verified for the name (public authorities and
   the site's own `ca.crt`; no switch to skip it). Proxy settings are ignored. A redirect is a failure. A complete status line is
   the answer; the rest is not needed and the body is not read. After 10 seconds the socket is closed, however slowly the receiver answers. A private address is a sign
   of the site's network, not a proof: a VPN or a provider may route such ranges.
9. *The path is a secret* (whoever knows a webhook's path can call it), like the token. Neither is shown again, logged or audited;
   both are in the database and its backups. Over `http` they and the message can be read on the network, which the page says.
10. *Failure.* Tried again after 30 seconds, then with growing pauses up to 10 minutes, each time with what is true then.
    After three failures operators and admins see it under "Worth a look", with a fixed reason (name not found, address
    not allowed, no connection, certificate, refused with status). A lost answer can cause a repeat.
    *Changed on 2026-12-26:* an alert goes only to a receiver that core has reached for 2 minutes, with no try unanswered since. To any other core first only connects.
    Home Assistant answers 200 from its first second on and drops what comes until it has started (seen with 2026.12.3), so a retry in those seconds
    lost the message. Since when it has been reached is kept in memory only, by the steady clock,
    for each host and port. So no save, clock jump or full disk can shorten the wait, and after a start of core every receiver is unknown (after a power cut both start at once). A
    stored state was tried first and dropped: each way to lose or misread it was a way to send too early. The price is 2 minutes for the first alert after each outage,
    each start of core and each new address. A message holds what arrived in the last 24 hours; what is due when core reaches the receiver is kept
    for a day, so no limit ends in the wait or in quiet hours that begin in it, also if the receiver is there only for moments. Each try without an answer drops from it what is older than 2 days.
    What is kept is stored, as a time of arrival and an end. While the store takes nothing it is known in memory only: if core is restarted then, an alert can be lost, be sent again, or one from more than 2 days ago be sent. Marks, the last result and the failure count, also those of the word of a full disk, are held together for the settings of one `on` and written as they are then by the next write that the store takes; a new `on` drops what was not written. A send that fails before the store was read once after a start is counted by itself, and the stored count is added at the first read. A waiting write does not hold up a test. `Sender` in `delivery.py` lists what holds, and `tests/test_alert_delivery_model.py` tries random sequences against the wait, and `tests/test_alert_delivery_random.py` against what is stored. Not covered: a receiver
    that was off only between two tries, and one behind a proxy that answers in its place.
11. *After a restore delivery is paused* until an admin turns it on again, because a copy of a server must not send as if
    it were the server (`server_upkeep.py restore`; by hand `core_snapshot.py restore --pause-alerts`). Upgrade and rollback leave it as it was.

12. *An event is looked at 12 seconds after its receipt,* because it is stamped before it is stored and storing can wait 10 seconds for
    the lock. One that takes longer than that is not sent.

**What it cannot do.** A server that is off sends nothing, so silence is not good news: something else has to watch the
server. While the store fails, core sends one message that says so, from memory, and nothing else. A `200` from Home
Assistant proves only that it was reached: it answers the same for a webhook id that does not exist. Whether a phone rings is up
to the receiver, and phone push usually passes through its maker's service: Home Assistant and ntfy do that by their own settings,
SignalWeave does not know of it. The guide has to say so. Names ending in `.local` are not expected to resolve inside a container.

**Rejected.** *A cloud push service:* not approved. *Sending from the dashboard's process:* it is the one that browsers reach.
*A container of its own:* the best separation, since core also holds the keys that sign settings, but backup, upgrade and
rollback have to stop everything that writes to the database and would have to learn it; the thread can move there later. *MQTT only:* needs no new
connection at all, but helps only those who run a subscriber, and the subscriber's account is one more to manage. *Several addresses:* a
receiver can fan out.

**Tried.** A throwaway script on 2026-12-23 with Python's standard library: a connection pinned to a checked address with TLS
verified by name, an unknown and a wrong certificate refused, a redirect not followed, an answer of one byte per second cut
off at the limit, an oversized header refused. Since then tried against ntfy and Home Assistant: docs/ALERTS.md, "What was tried".

**Tests it needs.** A receiver that hangs, redirects, drips or changes its name to a public address; a mask, a deletion and a sweep
between match and send; two threads and a restart in a cooldown; a clock set back; quiet hours; a restore; and that events are
stored at the same rate while a receiver hangs.

**Cost of reversing.** Low: drop the thread, the routes and the rows. Messages that were sent stay where they went.
Mail followed as ADR-0044.

### ADR-0029: Every count says when nobody was watching, from one function, and "not known" is an answer

**Accepted** (2026-12-23), experimental. Builds on ADR-0015, ADR-0024 and ADR-0027. Replaces the outage rule of `signalweave_analytics/metrics.py`. Item 2 of the roadmap.

**Context.** `outages()` (`packages/analytics/signalweave_analytics/metrics.py:43-82`) is the only rule that says when a camera was not counting. Few answers use it, and it knows only "gap" and "no gap":
- A camera silent for the whole window gives no gap, because a gap needs a healthy report inside the window (`metrics.py:66-70,79-81`).
- Only sensor ids ending in `-cam` are judged (`metrics.py:43,62`).
- Days after the last event are not named: `skip & set(daily)` (`apps/api/signalweave_api/app.py:459`).
- Failure reports are kept 730 days, healthy reports and counts 90 (`apps/edge/signalweave_edge/node.py:349`, `apps/core/signalweave_core/service.py:195`). Beyond 90 days the day list is still filled, with zeros.
- Data that was deleted or forgotten reads as a quiet day.

In all of these a 0 is shown as a measurement. Nothing records which cameras a site has, or when zones changed: descriptions are capped at 7 days (`service.py:197`), and an edit on the node leaves no other trace.

**Decided by the owner on 2026-12-23.** Core keeps a list of the cameras that does not expire, and for as long as the audit log a
record of when each camera's zones changed: names, and a hash that tells one shape from another, never a shape. A silent camera is
missing until an admin removes it. In Home Assistant `arrivals_today` is unknown, not 0, when no camera was watching. The
dashboard's export begins with the coverage rows unless a person unticks the box; the API does so only if asked.

**Decision.**

1. *One function.* `coverage()` in `apps/core/signalweave_core/coverage.py` answers for a period, a set of sensors, the event types that are counted, optionally a zone, and a role. Every consumer calls it. The replay is a pure function in the analytics package. `outages`, `incomplete_days` and the old `RULE` go, so that there are not two rules. How counts are put into days and hours is one module too (`apps/core/signalweave_core/arrivals.py`), used by the API, Home Assistant and the simulator.

2. *Three states,* for each sensor and each instant. The strongest claim is "no gap over 15 minutes known", never "complete".

   | State | Reason | When |
   |---|---|---|
   | `watched` | | Between two healthy reports of one run, at most 15 minutes apart; or since the newest one, if it is at most 15 minutes old and not the first of its run |
   | `not_watched` | `failed` | From a failed or degraded report to the next healthy one |
   | | `off` | Switched off |
   | | `restarted` | From the last report to the first of a new run, up to 15 minutes. Longer is `silent`. The edge marks only the first healthy report as `started`, so a fault counts as the first report of a run if the report that ends it is marked |
   | | `silent` | Over 15 minutes between two reports, or before the first stored report of an expected camera. A node sends what it never sent first and then what it tried longest ago (`Spool.pending` in `apps/edge/signalweave_edge/spool.py`), so a later report can arrive before an earlier one that is waiting to be sent again |
   | | `motion_only` | For vehicles: the camera could not tell a vehicle. For people, animals and packages alone: it could not, and had sent none of these under the same software |
   | `unknown` | `not_heard` | Nothing more since the last report. The node may be holding it back |
   | | `expired` | From before the time from which both the reports and the counted types are still stored |
   | | `deleted` | An admin deleted or forgot data of that time |
   | | `refused` | Counted events were refused while health reports went on (6) |
   | | `clock` | The node's clock was wrong or could not be checked (5) |
   | | `zone_not_reported` | For a zone: its camera did not name it then |
   | | `line_not_reported` | For a line, or passages: the camera did not name it, or had none, then |
   | | `not_recorded` | What the camera could detect, or which zones it had, was not recorded yet |
   | | `not_shown` | For a viewer, see 7 |
   | | `no_camera` | No camera is on the list for that time |

   `expired`, `deleted`, `refused` and `clock` come before every other reason. `motion_only` also replaces `not_heard`, because no late vehicle count can come, and `not_recorded` replaces only `watched`. If a run's first report is followed within 15 minutes by a fault or a switch-off, the time between is `failed` or `off`: that run never proved a picture. The threshold is the 15 minutes of the needs-attention list (`apps/core/signalweave_core/attention.py:245`), not the 30 minutes used so far. A run's first report proves only that the process started: without `restarted`, a node that crashes every 5 minutes and never sees a picture would read as watched all day.

   An hour is left out of learning and judging if any part of it was not watched. A day is left out if more than 15 minutes of it were not, so one deliberate restart does not cost a day. Time that is not covered counts as not watched, so today is always left out.

3. *Which cameras count: a list that does not expire.* The row `cameras` in `settings` holds for each camera: node, sensor, whether it is simulated, the stretches in which it is expected, and its present setup. Core keeps it up to date.
   - A camera is **expected from its first report until an admin removes it** or its node is forgotten. That its reports expire changes nothing: a camera that died 91 days ago is still expected, and still missing.
   - *Removing a camera* is a new admin action, "This camera was removed", with a date between its last report and now (default: the stamp of its last report; if that is over 5 minutes ahead of its receipt, the end of the hour of the receipt, because viewers are told the date). It is audited. It is refused while the camera still reports (a camera that is switched off goes on saying so; those reports neither block a removal nor bring the camera back). Earlier gaps stay. If the camera reports again it is expected again from then on. A renamed camera is the old one removed and a new one.
   - Until then a dead camera makes the totals incomplete. That is intended, but it must not go on by oversight, so the sentence beside the figure names the camera and offers an admin the button.
   - *What is a camera:* a sensor that says it sends vision events (`vision_events`), else one with stored vision events, else one whose id ends in `-cam`. A sensor that has health reports and none of these, nor a sign of another kind, is "kind not known": totals that could include it are `not_recorded` until it describes itself or an admin removes it.
   - A camera added yesterday does not make last month incomplete. It is listed under `changes`.
   - A listed camera that describes itself as no longer a vision sensor (its id was given to a weather sensor) ends at that stamp, and resumes if it says vision again. An explicit "no vision events" also outranks the `-cam` ending.
   - *Where it begins:* at the stamp of the first report that came live. If none did, at the start of the hour in which core received the first one: its stamp may be from a wrong clock, and the time of receipt itself is not for viewers.
   - *A forgotten node:* its cameras are expected again from the moment it returns or is restored. While an older version of core ran, only the table of forgotten nodes was kept, so `update` compares the list with that table each time.
   - *Simulated cameras* are expected only for simulated data, or for the time in which no real one was: a real radio does not stand for a camera. A simulated sensor that becomes real under the same id starts anew, also with its setup: what the simulator said of itself is not used for the real camera. Never the other way round: a simulator under the name of a real camera changes nothing, or a dead camera would drop out of the totals. A simulator that is to be counted needs a name of its own.
   - A sensor that is on no list, such as a radio, is expected from its first stored report. What it sends is told by the newest thing it sent, else by the adapter it says it is: a radio that failed before its first reading is missing too. If neither tells (a plugin that has not sent anything yet), it may be such a sensor: its gaps count, but that it reports does not show that anything was watched.

4. *A total over several cameras.* `watched` means that all expected cameras were watched. If one was not, the time is `not_watched`; if one is only unknown, `unknown`. `some_s` is the time in which at least one was watched. A 0 with `some_s` 0 is shown as "not known", never as 0. A zone's coverage is that of the cameras that report the zone, while they report it: a camera that no longer names the zone is left out while another one names it, and only otherwise is the time `zone_not_reported`.

5. *Time.* Event time is used, as for the counts, so a late backlog turns `unknown` into `watched` by itself: nothing is stored that would have to be corrected. `may_change` says that the end of a period is not settled. Reports are read on both sides of the period as far as one that proves the clock, which is live by the rules below and not by chance (after it: and is no fault), so the answer does not depend on where the period is cut. A day has 23 or 25 hours, and its `length_s` says so. The hours of the week are filled as the counts are, by the local hour of each instant, so an hour that comes twice has a `length_s` of 7200.

   *Clocks.* A report is *live* if core received it within 5 minutes of its stamp (`LIVE`, `apps/core/signalweave_core/alertrules.py:54`).
   - A run that began live is trusted, also in a later backlog.
   - A run whose first report was not live is trusted once a live report follows without a gap over 15 minutes. If the stamps jump first, or no live report comes, its reports up to the first live one are not believed. This is the node without a battery clock that boots offline after a power cut.
   - A report stamped over 5 minutes after its receipt is not believed either. In a backlog from such a clock one stamp is the present by chance, so a live report vouches for nothing if one that is ahead was received with it or within 5 minutes after it.
   - Reports that are not believed are taken out, and two stretches are `unknown`: the time their stamps name, which holds events that belong elsewhere, and the time from the last believed report to the next believed one. What lies between the two is not touched, or one boot with a clock at 1970 would blot out all history.
   - A smaller offset changes nothing: it moves few counts into another hour.
   - Simulated sensors are not judged, because the simulator's clock runs 60 times too fast on purpose (`docker-compose.yml:33,55`).

6. *Data that is gone or never came.*
   - *Expired:* the age limit of the health reports, of the audit log and of the counted types, with their caps (`service.py:197-199`). So radio spectra are "not known" after 7 days although the radio's health is known for 90. What a sweep took while a setting was shorter also moves the limit, by the records of the settings and the sweeps (`_kept_from` in `coverage.py`), never by the oldest event that is left: that may be of any sensor, of a forgotten node, or hidden from a viewer. A sweep is recorded only if it removed something, so for a viewer one counts as made just before each change of a setting: undoing a mistake within the hour costs viewers what the short setting would have taken. `retention.changed` holds the days before the change (`was`); for older records in a pruned log one day is assumed.
   - *Deleted:* the audit log records the ranges (`service.py:1354-1357`, `apps/core/signalweave_core/privacy_surface.py:510`). A deletion that could reach the counted events makes its range `unknown`, up to the time it was made, because later events are still stored (and up to 5 minutes more, or to the next report if that is sooner: a clock may be that much ahead); if it could take health reports, also the time to the nearest report on either side, up to 15 minutes; one limited to a sensor or zone does so for that sensor or zone and for totals that hold it. "Forget" also matches by time of receipt (`privacy_surface.py:444-452`), so the stretch around each health report received in the range that was held back counts too, and if the range fell between two reports of a backlog, the stretch between those, also if only the later one was held back and it came within 5 minutes after the range. A record whose prefix is no whole type names the known types that begin with it, so that a deletion of `weather.` does not touch the vehicle counts; an older record does not, and may have been any. A deletion of simulated events only never changes the state of a real sensor, whatever source is asked for.
   - *Refused after a consent ended:* read from the audit log's consent records, not from the refusals, because the time of a refusal would tell when there was activity. A consent counts as ended from its deadline, once core has noted that it passed.
   - *Refused for another reason:* a node and a server of different versions, or a plugin, can lose every count while health goes on. The edge already reports what it drops with the sensor and the type (`apps/edge/signalweave_edge/privacy.py:55-71`). Core's own refusals of a valid event get the node, the sensor and the day of its stamp in their audit record: once for each sensor, reason, type and day while core runs, and only for a sensor that core has events of, so that a name made up by a sender is not kept. A refused event of a counted type makes the whole UTC day `unknown` for that camera, for every role. A masked zone is not a refusal: the edge sends nothing about it, and nothing here depends on it.
   - *Restored from a backup:* `scripts/core_snapshot.py carry` brings back the events since the backup, but not the audit records of deletions and refusals, because an admin has to repeat the deletions. If there were any, its record `restore.carried` says from when to when, and that time is `deleted`.

7. *Viewers.*
   - Judged by the same health reports as for others. No time of receipt is shown: where one is the limit, it is rounded to the hour (`known_from`, and the beginning of a camera of which nothing came live). But receipts decide `clock`, `expired` and part of `deleted`. Nothing depends on `node.status` or on lost events.
   - Reasons a viewer may read: `failed`, `off`, `restarted`, `silent`, `not_heard`, `expired`, `motion_only`, `no_camera`, `not_shown`. `place_not_shown` only for an account limited to places (ADR-0041). Any other is `other`. For `refused` a viewer therefore learns at most that something was amiss with that camera on that day.
   - *Zones:* the coverage of a zone is that of the cameras that show it to the viewer now. Which cameras named it earlier is left out completely, so a zone that was masked for a day looks the same as one that never was. `changes_from` and `zones` are null, and `changes` holds only when a camera first reported, was removed or returned. The page says, always and to every viewer, that zone changes are shown to operators only and that the figures cover what this account may see.
   - *What is a camera* must not follow from an event in a zone that is not shown: until it has described itself, a camera is judged for a viewer by its name and by the events they may see. A deletion that removed nothing counts for a viewer like any other, or it would tell whether there had been an event.
   - *`not_shown`:* a camera without a health report for 7 days (or as long as short-term data is kept, if that is less) no longer shows its zones to viewers, so its earlier events are missing from their figures. For a viewer all its time is `not_shown`. This is decided from health reports alone. A camera that reports, with every zone masked or without zones, is judged like any other: the server cannot tell the two apart, and must not hint at it.
   - *Before the first description* the ability to tell vehicles is taken from the stored events that this viewer may see, not from the days on the list, which would tell of others. Until descriptions cover the period, such an event can change a viewer's state there.
   - *A forgotten node:* its cameras are left out completely. Once it is back, they are shown as if they had only been silent, without the time of the forget or of the return: the return is the receipt of whatever the node sent first, which may be an event in a zone that is not shown. So for a viewer the time in between is `silent`, while an operator sees that the camera was not expected.

8. *When the setup changed.* Which zones existed last month cannot be derived from anything stored. Every 5 minutes core reads the complete descriptions stamped after the last one it took (each entry keeps that stamp: SQLite uses arrival numbers again after a deletion), in order of arrival, and compares each complete one with the present setup in the list. For each difference it writes the audit record `sensor.setup`: node, sensor, the stamp of the first report that says so and of the last one before it, adapter and version, what it can detect, and each zone's name with a short hash of its shape. The record also holds the setup before it, so that it explains the change when older ones are pruned. A description is complete only once a health report that the camera made later has arrived, or the next description of the same camera (a failing camera sends no health, so a change of its zones is then taken up to an hour later), because the connection can drop in the middle of one. If the camera says nothing more, it counts an hour after it came, by core's clock (ADR-0041). No other report completes it: a viewer may not read those, and must not learn from an answer that one came. The next description is the accepted exception: a viewer may not read it either, but what it says is a fact of the setup, and it tells nothing of a hidden zone. A description that may have lost zone reports to a deletion or to expiry is skipped, or the deletion would read as "zone no longer reported". So a change that was made and undone during an outage gives two records.
   - *The first description of a camera* is a starting point, not a change. From then on `changes_from` counts.
   - *Before that,* zones are `not_recorded`. Whether the camera could tell vehicles is taken from the stored vehicle events when the list is first made: `watched` from the day of the first to the day of the last, or up to the first description if that names vehicles. Other time is `not_recorded`. A description does not speak for the time before its own stamp, except that the first one does so for up to an hour, if the camera was first heard then: it describes itself hourly. Between two descriptions that disagree nobody knows when it changed, so that time is `not_recorded` for vehicles and `zone_not_reported` for a zone.
   - *Why the audit log:* these are records about the install, like the pushes that already name zones there (`service.py:668-672`). It needs no migration and works on both backends. The list is one more row of `settings`, like `zone_reports_gone`. Older code ignores both, so `schema_version` stays 1 (ADR-0026).
   - *Retention:* changes as the audit log, 365 days by default. Core keeps the cutoff of its last prune (`audit_from` in `settings`), because the oldest record left may be much newer than that; after a prune by an older version that record is the limit. The present setup stays in the list, so it is not lost when its record is pruned.
   - *Deletion:* neither is deleted by range. They hold no shape, no event and no time of activity.
   - *Masks:* a masked zone is missing from the description, as it is on the operators' map today. The record says "no longer reported", never "masked".

9. *Lost events.* Core knows how many a node lost and when it heard so, not which hours. Operators get a note beside the figure, and then not the sentence that no gap is known. It changes no state.

10. *One snapshot.* Counts and coverage are read in one database snapshot. Otherwise a backlog that lands between the two reads would make a period `watched` whose events were not counted.

**The answer.** An added `coverage` object. No existing field changes its type.
```json
{"since": "2026-12-16T23:00:00Z", "until": "2026-12-23T11:00:00Z", "state": "partly",
 "length_s": 561600, "watched_s": 540000, "not_watched_s": 12000, "unknown_s": 9600, "some_s": 540000,
 "now": "watched", "may_change": false, "known_from": null, "changes_from": "2026-12-20T08:00:00Z",
 "gaps": [{"from": "2026-12-22T10:00:00Z", "to": "2026-12-22T12:40:00Z", "state": "unknown",
           "reason": "deleted", "sensors": [{"node_id": "porch", "sensor_id": "porch-front"}]},
          {"from": "2026-12-19T01:10:00Z", "to": "2026-12-19T04:30:00Z", "state": "not_watched",
           "reason": "silent", "sensors": [{"node_id": "porch", "sensor_id": "porch-front"}]}],
 "gaps_more": 0,
 "sensors": [{"node_id": "porch", "sensor_id": "porch-front", "state": "partly", "length_s": 561600,
              "watched_s": 540000, "not_watched_s": 12000, "unknown_s": 9600}],
 "changes": [{"at": "2026-12-21T09:02:11Z", "after": "2026-12-21T08:40:02Z", "node_id": "porch",
              "sensor_id": "porch-front", "what": "zone_shape", "zone": "Porch"}],
 "losses": [], "rule": "..."}
```
- `state` is `watched`, `partly`, `not_watched` or `unknown`: the one state of the whole period, else `partly`. The three times add up to `length_s`. `until` is never later than now. `now` is null for a period that is over, and `known_from` and `changes_from` are null if the whole period is covered. `gaps` holds the newest 100, newest first; sensors with the same start, end and reason share one, so with several cameras they can overlap. `losses` holds `{node_id, lost, damaged}`.
- `what` is one of `first_report`, `returned` (it reports again after it was no longer expected), `removed`, `zone_added`, `zone_shape`, `zone_not_reported`, `detector`, `software`, `choice` (another prepared camera was chosen, ADR-0031; the answer does not say which, and a viewer is not told; the audit record has the name), `view_taken` (ADR-0035).
- `/api/summary` adds `coverage.days` and `coverage.weeks` (by the keys of the counts: state, the times, and `over`: false for one still running), `coverage.zones` (by name) and `coverage.hour_of_week` (7 by 24: `watched_s` and `length_s`). The object covers every figure in that answer that is made from camera events, also stays, visits and occupancy.
- `arrivals_by_day` keeps its integers. Both run up to today. `incomplete_days` holds the days left out by the rule in 2, and today, also after the last event.

**The export.** By default the nine CSV columns (`apps/api/signalweave_api/exporting.py:15`) and the JSON lines stay as they are, and the header `X-SignalWeave-Coverage: partly; watched_s=...; length_s=...` is always sent. With `coverage=rows` the file begins with rows in the same nine columns, so an empty export still says that nobody was watching. The dashboard has a box beside its export buttons, "Begin the file with rows that say when nobody was watching", ticked at first. After saving, the page says how many events and how many such rows the file holds.

| time_utc | time_local | event_type | node_id | sensor_id | zone | data | confidence | metadata |
|---|---|---|---|---|---|---|---|---|
| start of the period | same, local | `coverage.summary` | | | | `coverage` | | `until`, `timezone`, the filters, `state`, the times, `known_from`, `changes_from`, `losses`, `rule` |
| start of the gap | same, local | `coverage.gap` | node | sensor | | `coverage` | | `until`, `state`, `reason` |
| time of the change | same, local | `coverage.change` | node | sensor | zone | `coverage` | | `what`, `after` |

The history and the export go by all sensors that report their health, or by those the filters leave. In a list of everything, each sensor has the limit of what it sends: a radio is `expired` after 7 days, a camera beside it after 90, so a list of one camera does not depend on any radio. What a sensor says of itself (`sensor.adapter`, `sensor.zones`, `node.status`, `node.command`) is not counted in it. A deletion counts for the sensors that send such events, or of which nothing tells what they send.

The history of alerts and the word for the cameras now ask once for each source, zone and kind of the rules, and give the worst of the answers. One question for all of them would let a real camera stand for the simulated one of another rule.

JSON lines carry the same as objects with `timestamp`, `event_type`, `node_id`, `sensor_id`, `zone` and `metadata`. They have no `event_id` and no `provenance`, and are not events. No event type begins with `coverage.`. All gaps are written, not only 100.

**The report** (`GET /api/report`, experimental) is a CSV file of totals with one row for each day or ISO week and area, the site first and then each zone. Its columns are `REPORT_COLUMNS` in `apps/api/signalweave_api/exporting.py`:
`period, starts, ends, timezone, ended, area, zone, data, vehicles, people, animals, packages, state, length_s, watched_s, not_watched_s, unknown_s, some_s, reasons, setup_changes, may_change, figures, made_utc, view_notes`, the columns of lines if a line is in the file, and last `node_losses`.
The counts and the state are those of the dashboard (`arrivals.totals`). A count of 0 with `some_s` 0 is an empty cell. A camera that says it can tell no vehicles, but sent people, animals or packages under the same adapter and version, before the next change, counts as watching here for that time; the cell for vehicles is empty instead of 0 unless a camera that can tell them watched. `reasons` are the words of decision 2, `setup_changes` those of `changes`, joined with `;`. `may_change` is `yes` until 15 minutes after the end of the period, and if `not_heard` is among the reasons or hidden behind one that comes before it.
A viewer's zones are those that the cameras of the figure show them now (`Coverage.to_list`), so a masked zone is absent, and every viewer's file says `limited`. Nothing is stored.

**Words on the dashboard** (fixed texts, chosen by reason; colour is never the only sign):

| Case | Text |
|---|---|
| Watched | "No gap over 15 minutes known." |
| Watched, but the node reported losses (operators) | "No gap over 15 minutes known, but porch lost 40 events. The real number may be higher." |
| Partly | "Not watched for 3 h 20 min. The real number may be higher.", then a sentence for each reason |
| Partly, while another camera was watching | "Not every camera was watching for 3 h 20 min. The real number may be higher." |
| A figure that is not from cameras alone (radio, history of all kinds) | The same of "sensors": "No reports for 3 h 20 min. Something may be missing." |
| More than 100 gaps | "29 earlier gaps are not listed here, so the reasons above do not explain all of this." |
| `failed` | "porch-front reported a fault from 02:10 to 05:30. Counts from then may be missing." |
| Count 0, every camera `not_watched` | "–" and "Not known: no camera was watching." |
| Count 0, otherwise nothing `watched` | "–" and the text of the reason |
| `not_heard` | "Nothing more heard from porch-front since 14:05. What it counted may still arrive." |
| `expired` | "Not known before 24 September: records from then are no longer kept." |
| `deleted` | "Not known from ... to ...: data from then was deleted." |
| `refused` | "Not known for 21 December: events of porch-front were refused. The node and the server may have different versions, or a consent has ended." |
| `clock` | "Not certain from ... to ...: the clock of porch was wrong or could not be checked." |
| `not_recorded` | "Not known before 16 December: it was not recorded yet what porch-front could detect." |
| `other` (viewers) | "Not certain from ... to ...." |
| `no_camera` | "No camera was set up before 3 December, 18:00."; for other sensors "No sensor for this was known before ..." |
| Camera switched off all day (admins) | "old-cam is switched off. If it was removed, say so here." with the same button |
| First day of a chart, begun within the day | "Only the time from 17:00 on is counted here." |
| A time in the hour that comes twice | "01:45 (UTC-04:00)" |
| Camera back after its removal | "porch-front reported again on 5 December at 04:00. Before that, nothing counted as missing without it." |
| Long silence (admins) | "old-cam has sent nothing since 3 October. If it was removed, say so here." with a button |
| Change (operators) | "The zone Porch was redrawn on 21 December at 10:02. Counts before and after are not comparable." |
| Always (viewers) | "The figures cover what this account may see. Changes to zones are shown to operators only." |
| Empty history | "No events match, and porch-front was not watching from 02:10 to 05:30." |

**What it cannot say.**
- That the picture was usable: a covered or moved camera reads as watched, with a note beside it if its checks are on (ADR-0035), and so does a frozen one unless its check is on (ADR-0032).
- That the settings of a node's detector or radio changed before the node named them, or on a node that does not. Since this was built (experimental), `sensor.adapter` carries `settings`, a hash of them: a camera's change is recorded with its setup, a radio's is read from the descriptions that are still stored, so it ends with their retention (7 days). The switch of a moving node to other radio settings is not listed (those readings are marked `moving`), and `/api/rf/baseline` compares across a change without saying so. A server older than the key refuses a newer node's whole description, so the server is upgraded first.
- That a clock was wrong by less than 5 minutes; that it was set wrong in the middle of a run that began live; or that a node booted offline with a clock that was less than 15 minutes behind.
- Which hours lost events belong to.
- That two installs share a node id: the reports of one hide the death of the other. The needs-attention list shows that conflict while it lasts (ADR-0016), and the counts of both are mixed anyway.
- That a camera which cannot write its preview picture still counts: it reports a fault (`adapters/vision/signalweave_adapter_vision/camera.py:354`), so it reads as `failed`. That errs towards "not known".
- That a sensor also sent readings of another kind than its newest one, in a list of everything: what is kept for days then does not limit its time (the simulated radio's `wireless.` and `rf.` events, and `presence.`, are looked for).
- That a plugin asked for its events to be kept for less time than their type allows. No adapter in this repository does so for camera events.
- For a viewer, about 2 hours after a camera returns from a long absence: its zones are not shown yet, so its events are still missing.
- Where real and simulated cameras are mixed: a real camera that never said which zones it sees may see any of them. A simulated camera then does not stand in for it, and its zone reads "not known". A viewer is told of the cameras that show them the zone, since only what those count is in a viewer's figures: if that is a simulated one alone, nothing says that a real one is there.
- A refused event that is not a valid event at all, because its node and sensor cannot be trusted.
- That a camera which an admin removed is back, if its clock is behind the date of its removal and never put right: its reports look like a backlog from before that date. Its counts land in that time as well. It is expected again from the first report with a right clock.
- That a node was down for up to 15 minutes before a fault, as long as the fault lasts: only the report that ends it tells whether a new run had begun.
- After a repeated deletion that no longer finds anything: a deletion that removed nothing is ignored (not for viewers, see 7).
- That a node was forgotten and came back while an older version of core ran, if both happened before the newer one looked again: its cameras count as expected, and so as missing, in that time.
- All of what "Forget" deleted, if its range begins between two receipts of one backlog and the last report of that backlog was less than 5 minutes late: then only the range itself reads as deleted.
- That an event was deleted after a backup, if it was stamped before the backup but arrived after it: once the backup is restored, that time still reads as watched.
- What was stored before a sweep under a shorter "long" retention, once that setting is long again: the sweep's record does not say whether a fault was among what it took, so that time reads as `expired`.
- A clock that is wrong for days while single reports seem to come live is judged by the reports of about five days around the period, not by all that are stored. So an hour that was sent late, after such a clock was put right, can read as "not known" when it is asked for alone, and as watched in a longer period. If no report at all came live, all of that camera's reports are read, as for the longest period.
- A message that was sent (ADR-0028) is not corrected when a backlog arrives, and says nothing of a changed zone or setting. `/api/events` and `/api/presence` answer with a bare list, which has no room for the object (see the additions below).

**Added 2026-12-28** (experimental, made-up data only). Where a figure had no room for the whole object, it got one word of it:
- Home Assistant: `vehicles_present` is unknown, not 0, unless the cameras are watching now (the newest stretch of the last 15 minutes: a fault earlier in them does not count). A number above 0 is sent as it is, as the dashboard shows it.
- Walk test: a zone not seen says when the camera was not watching, or is not known to have been, for part of the walk.
- `/api/presence`: each item has `watching`, the sensor's state now. The card says "not known now (last: ...)" otherwise.
- `/api/unrecognized`: `coverage` of the presence sensors on record (a stored `presence.` event, or `sensor.adapter` saying `presence`), `no_answer` naming those with no stored answer about unrecognized devices, and a stretch ends at a time in which its sensor was not watching. Watched means that the sensor reported, not that it looked for unrecognized devices or could see every device. A sensor of which neither is stored any more is not listed, and one whose `report_unrecognized` was switched off cannot be told from a quiet one.
- Only when asked for (`coverage=`), so that what the dashboard polls costs no more: `/api/events?coverage=header` sends `X-SignalWeave-Coverage: <state>; since=...; watched_s=...; length_s=...`, from the oldest event that `limit` selected (with none, 24 hours ago) to now, and none for a `type` or `prefix` of a kind that coverage is not told of, or if the oldest is stamped ahead of the server's clock. `/api/first-run?coverage=state` adds `coverage_24h`, and `/api/history/choices?coverage=state` adds `coverage`, each with `state`, `watched_s` and `length_s`. Each goes by what the account may read, as `/api/history` does.
- `/metrics`: `signalweave_radio_coverage_seconds` and `signalweave_camera_setup_changes`, without names or other labels than the state. The radio metric takes only sensors known to send radio readings, unlike `/api/rf`, which also lists one of which nothing tells what it sends.
- `/api/timeline`: `coverage` with the changes and, of every node with a row, the losses; `changed` cells for cameras, zones and lines.
- Report: the last column `node_losses`, empty for a viewer. Lost events have no time, so it marks every row whose period began before core was last told of that kind of loss (lost events and a damaged store each have their own time), for as long as the loss is shown (7 days). The number is the total still shown.
- Alerts: the history lists the changes; a banner of something that cameras see has `changes`, the kinds that fall in its cooldown, for a viewer only that a camera came or went.

**Rejected.** *A table of coverage per hour:* faster, but every late event, deletion and sweep would have to correct it. *Ending a camera by itself after some days of silence:* a dead camera would drop out of the total and make it look complete, which is the fault this removes. *Deriving zones from the events in them:* a quiet zone would seem not to exist, and it would bring back masked ones. *The 24-hour strip as the source:* it goes by time of receipt, so a delivered backlog stays silent there. *Marking silence as `not_watched` at once:* the node may be watching and unable to send. *A second file for the coverage of an export:* it gets lost.

**Tried.** On 2026-12-23, throwaway scripts with synthetic reports, SQLite, a machine under heavy load (load average about 25 to 33).
- *The rules for runs and clocks:* a power cut followed by a boot with an old clock gave `unknown` for the powered-off time and for the offline run; a restart during an outage with a right clock and an ordinary backlog stayed `watched`; twelve starts 5 minutes apart gave 0 watched; a clock 3 hours behind and one 10 minutes ahead gave `unknown`; one 3 minutes ahead for 30 days stayed `watched`; one restart cost 3 minutes.
- *Reading:* a file of 1.35 GB with 4 cameras, 365 days, 420,480 health reports and 700,800 camera events, warm cache, median of 5. With the new index, which begins with the event type, 90 days took 0.16 to 0.17 s and a year 0.65 s. Today's query took 0.16 s and 0.74 s. Without an index of its own the new read took 0.82 s and 1.81 s. An index beginning with node and sensor was not chosen by SQLite. The new index took 38 MB, the one it replaces 36 MB, and 7 s to build.
- *Not measured:* a Pi, a cold cache, PostgreSQL, a whole summary. *Not tried:* HTTP routes, a browser, Home Assistant, a real clock fault.

**Tests it needs.** See the plan: each row of the table of states, each old false zero, a camera dead for 91 days, a viewer who must not be able to tell a mask from a removed zone or from none, both clock changes, a deletion during a request, and that all consumers give the same state for the same period.

**Cost of reversing.** Low for the function and the fields. The setup records stay in the audit log until they expire, and the list is one row that older code ignores. Learning starts to leave out more hours than before, so some typical values may show "learning" again.

### ADR-0030: A count check compares a person's taps with the camera's counts, and the taps do not outlive the result

**Accepted** (2026-12-24), built, experimental: `signalweave_analytics/accuracy.py`, `signalweave_core/countcheck.py`,
`static/countcheck.js`. The owner accepted the choices as built on 2026-12-29 (ROADMAP.md).

**Context.** Nothing says how many of those who pass a camera are counted. A walk test shows only that a zone sees somebody.
A person who stands there and taps can tell, but a list of taps is a list of the times at which somebody passed.

**Decision.**
1. *Rule 1 of matching.* A count belongs to a tap if it is stamped from 5 seconds before to 10 seconds after it: the
   tracker needs about 2 seconds to report an entry, and people tap a little late. Taps and counts are paired one to one,
   in order of time. All windows are equally long, so no other pairing finds more hits. A camera's count is a visit as in the site's totals
   (`zone_counts`): one track is counted once per zone, and motion is no visit. Each result keeps the number of the rule.
2. *Not everything is judged.* A pass whose window touches time that is not known to have been watched (ADR-0029) is left
   out, hit or miss. A count without a tap is false only if its whole possible time lies in the check and was watched.
   There is no result if another camera was chosen for the sensor during the check (ADR-0031), also for a moment, or if its description names another kind of camera. Nor if the zone was redrawn during the check, or was not reported for a part of it, if the camera's software or detector changed during it, or if nothing could be judged and no count was false. Nor
   without a health report on each side of the check, within 10 minutes, that came within 3 seconds of its stamp: otherwise
   the node's clock is wrong, was set during the check, or could not be checked.
3. *The phone's clock is not used.* Core stamps the start; the page sends the time since then, and core believes it only
   while its own clock agrees within 2 seconds. Each tap has a number, so a repeated or late request changes nothing. After
   2 minutes without contact, or an hour, the check is over.
4. *The camera's count would steer the person.* Until the result is there, no answer of these routes holds it, and
   the page that taps asks the server for nothing else and shows no other answer; what was begun before goes on afterwards. Another screen, or another tab, can still show it.
5. *The taps are deleted* when the result is fixed: 90 seconds after core received a
   report that the camera made after the end, usually within minutes. The 90 seconds are for a count that the node sends
   again after 30 and for a description of the zones, which core reads after a minute. Without such a report the taps go 23
   hours after the start, and the check has no result; nor has it one if core's clock is set back by more than 15 seconds
   until then, because the age of the taps is then not known. They go at once with the check, with the
   events of that time (delete, forget) or with the node. A snapshot or backup made by `core_snapshot.py` leaves unfinished checks out;
   its working copy has them for a moment, and one that a killed run left is deleted by the next run. A record that core
   cannot read is deleted, and does not stop the others. The
   totals stay as long as standard data, at most 200 results.
   *A line* (added 2026-12-28) is checked one way at a time, "in" or "out": the taps are the passages that way, and the
   counts are the `crossed_` events of that kind, way and name, each one (a passage carries no track number). One the
   other way is neither a hit nor a false count, so a passage that was counted the wrong way round is a miss. A check of
   each way can run at once. There is no result if the line was moved, turned round or not reported during the check.
   The record holds `line`, the line's name, and `way`, and no `zone`. A server from before this cannot read such a
   record and deletes it with the next look, as any record that it cannot read: after a change back to an older version
   the results of line checks are gone, and none is taken for that of a zone of the same name.
6. *What is said.* A finished check says so if the zone, or the camera's software or detector, has changed since: it is about the old one. "18 of 20 passes counted", never a percentage, a score or "proven". From 10 judged passes on, a 95 % range
   (Wilson) in words. One place, one time, one person.
7. *Everything is one row of `settings`*, written under the `audit` lock that deletions hold as well, so none can miss a check.

**Rejected.** Taps stored as events: they would be kept, exported and sent like sensor data. Nearest-first pairing: it can
find fewer hits. Correcting the node's clock by its reports: an offset cannot be told from a slow delivery. A result while
the check runs.

**Limits.** Core deletes the taps, so while core is stopped they stay, until its next start. A copy of the database made
by other means can hold them: so can the raw copy that an upgrade which goes back keeps (docs/DEPLOYMENT.md), and the
working copy of a killed snapshot until the next run in the same place. Core notes the time every 5 minutes, so a clock that is set back by less than that while a
check waits can go unnoticed, and the taps then stay that much longer. A count that core fails to store three times
in a row can come after the 90 seconds, and is a miss. So is a passage that the node tells only when the track ends
(ADR-0038), if that is after the result was fixed; and one left out near a hidden place. A node's clock that is set back and then right again during one check is
not noticed: its reports look like slow ones. Who taps can be wrong; the range covers only chance, and it assumes that passes are independent.

**Cost of reversing.** Low: drop the routes, the page part and the settings row. Changing the rule makes older results
incomparable, so its number must be raised.

### ADR-0031: The dashboard chooses between settings that were prepared on the node
Built (2026-12-24), experimental, off by default. **Widens ADR-0010**; the owner decided on 2026-12-29 that it stays.
Tested with synthetic data and stand-ins for real sensors; nothing was tried on a Raspberry Pi or with a device.

**Problem.** To go from a simulated sensor to the real one, a person needs a terminal. The dashboard may only switch a sensor
on or off, and letting it send an address, a device path or a mask would hand all of ADR-0010's limits to whoever holds
an admin session.

**Decision.** The person at the node's terminal prepares alternatives: `[[option]]` blocks in `edge.toml`, made by
`--offer` at the install or `firstrun offer`. The node reports their names and types (`sensor.option`). An admin chooses
one by name; the command is `{"options": {"<sensor id>": "<name>"}, "real": ["<sensor id>"]}` in the signed command of
ADR-0010, where `real` lists the sensors for which the choice starts a real one. Two more names
always mean the same: `installed` is the sensor as its `[[adapter]]` block has it, and `absent`, only if it was offered
and only in place of a simulated sensor, is no sensor.

**What a stolen admin session, or a hole in the API, could newly do**, on a node with options and a command key:
- Start a real sensor that was prepared but has never run, a camera above all. Before, it could only start a sensor that
  the installed settings had. The page and the API ask for the account's password again, so a stolen session alone is not enough.
  **A hole in the API that lets an attacker queue commands, or a compromised core, goes around that question**: the
  node cannot know whether a person was asked.
- Put a simulated sensor in the place of a real one, or go to another prepared camera, without a password. The dashboard then
  shows SIMULATED or the other choice, and the audit log has who did it, but real counts are missing meanwhile.
- Learn the names and types of what is prepared (operators and admins see them).

It still cannot send or read an address, a password, a path, a mask, a frequency band or a position; add an option;
remove a mask; choose for a node without options; or start a sensor that is switched off (that takes the ordinary switch,
as before). What a person offers is therefore the limit: offer a camera only where an admin may start it at any time.

**Controls.**
- *Names only.* `validate_settings` is one function for the API, core (when queued and again before signing) and the
  node. A name is a label of the shape that zone names have, never an address or path, and holds no 12 hex digits in a row, also not with - or _ between them (a MAC, a serial number). A choice comes alone: not with another change
  of the same sensor.
- *In order.* A choice is refused (409) while the sensor is being switched on or off, and new zones while a choice waits, or they
  would be saved for another camera. Core sends a node one command at a time, except that an "off" goes past all that waits and ends
  a waiting choice of the same sensor (ADR-0010). A choice that was not sent within its time is not started later, also when an "off" went ahead of it.
  The node sends its answer after the new list, description and zones.
- *The node decides.* It takes only what it offers. A type outside the closed list, a plugin, the sensor of enrolled
  devices or another kind of sensor cannot be an option. If one block of a sensor cannot be used, nothing is offered for that sensor;
  if it is not clear which sensor a block is for, nothing at all. The log says so and repeats no setting.
- *Masks add up.* Whatever is chosen, also `installed`, a camera has every mask of its `[[adapter]]` block and of all its options, and
  every zone whose name is in `masked_zones`, also on a node without a command key and if nothing can be offered. **A mask that
  itself cannot be read is not applied**: an unreadable mask of the installed camera keeps that camera from starting, but one in an option
  only ends the choices, with a warning in the log, and the installed camera goes on without it. A mask in a block for an unknown
  sensor counts for no camera.
- *Off stays off*, also for a sensor whose consent has ended; and a sensor that is absent can still be switched off.
  Core's maintenance list is not touched by any of this.
- *The terminal wins.* A choice holds a hash of the installed block and of the option. If either is edited, it lapses at the
  next start. `sensor use` on a sensor with options also writes a number (`revision`), so that it ends a choice even if
  the settings are the same as before.
- *A real sensor needs the password*, also when a revert starts it, and a code if the account has a second step (ADR-0034). Simulated is only what the node calls so and is of a type that begins with `sim-`, or `absent`. What the server took for real
  is in the command (`real`). Core does not sign it if its newest list says that the choice became real since; without a list, or once the
  command was sent, it leaves that to the node, which refuses the command if it is not so, for example because the option was edited since the last report. A
  missing and a wrong password get the same answer, wrong ones count towards the login's limit, and a wrong one is audited.
- *Sign out everywhere* ends every session of the account, the asking one included, on the server, also when the audit log cannot be written (the
  server's log then says that the record is missing). A choice whose password is being checked at that moment is not sent, and an export that
  runs breaks off at its next batch; what has left by then is gone. Any other request that has begun is finished.

**Order on the node.** Check everything, make the new sensor (this opens no device), write the choice and the command's
number to `remote.json` in one atomic, synced write, stop the old one, start the new one. If the write fails, the command
is refused and nothing has changed. So a power cut leaves either the old state or the new one, and a command that takes the
process down is never applied twice. If only the sync of the directory fails, the choice counts as saved, because the new file is in
place; a power cut may then still bring the old state back.

**Falling back.** A choice is on trial until the sensor has worked for five minutes in one run without a fault. The state holds
how many runs of the node have begun with it on trial and not ended cleanly; after three such runs the node goes back to what is installed
and says so. Only runs since the choice count, and only those in which the sensor was not switched off, a clean stop does not, and a run of 30 minutes forgives those before it.
No clock of the day is used, because that of a Pi can be wrong at boot. The node cannot tell what ended a run, so another fault or
power cuts in that time also end the trial. A device that is only missing is no crash: the sensor reports a fault, the others go on, and the choice stays.

**The node never puts a real sensor in the place of one that is not real by itself.** Where a real sensor is installed and a person chose a
simulated one (or none), crashes do not end the choice. If it cannot be had at a start (it cannot be made, or a block in
`edge.toml` cannot be used), the sensor is switched off and stays so until a person switches it on. Only a person starts the
real one: by a choice, with the password; by the ordinary switch; or by editing that sensor's blocks at the node, which ends the
choice ("the terminal wins"). A real choice may fall back to an installed real sensor: that is what the owner of the node set up.

**If the state cannot be read** (`remote.json` is there, but damaged or not readable), every "off" and every choice is lost with it. The node
then switches off **every sensor that is really one**, with or without options, says so in its log, and they stay off until a person switches them on. Zones,
masks and simulated sensors are as in `edge.toml`. A sensor that is off by mistake is shown as switched off, and one click ends that; one that runs
by mistake (a camera that somebody switched off, or the real one in place of the chosen simulated one) is not seen by anybody. Only those with options would not be
enough: an "off" can have been for any sensor. Until somebody has switched such a sensor on, or off again ("Keep off" in Admin), its
`sensor.health` says `disabled` with the error `StateUnreadable`, also after more restarts, and it stands on the attention list (`state_unreadable`), so an alert can be
sent. An older core accepts that report, but shows only a sensor that is switched off. The node cannot tell the stop of an ended consent from a person's "off": it ends the item too. The file that could not be
read is kept as `remote.json.unreadable`, the newest one only. A single entry that is wrong is left out, the rest
counts. A file that is missing means that nothing was set, as on a new node: whoever deletes it, and the kept one if there is one, starts what is installed.

**A choice together with an "on" of another sensor** is saved as `failed` until that sensor has started. If the start takes the node down, the choice stays, the
sensor is off, and the answer says that the change was not carried out as a whole.

**Zones** are kept per choice, because another camera has another view. The state's top-level `zones` stay those of the
installed one, which is what an older version applies. A command with zones says which choice they were drawn for (`zones_for`; core
adds it for a sensor that has choices), and the node refuses them if the sensor is something else by then, for example because it gave
the choice up while they waited. Without `zones_for` they are for what is installed. A revert of zones is refused (409) if the sensor is now something
else than what they were sent for.

**Revert** goes back to the choice before only if that is known: not if the node's list disagrees with the last choice it applied, as
between its answer and its list, or after it gave a choice up or it lapsed.

**The log** of the node names the class of an error. Its text is added only if our own code wrote it (`Reason` in the SDK), or, for an
error of the system, the fixed text for its number.

**Old and new together.** An older node reports no options, so there is no button. An older core refuses the new event type and
audits each refusal (some per hour and node). A node that goes back to an older version **ignores the choice and starts what is installed,
perhaps the simulated sensor**; `rollback` says so. Core takes a list for current only if it is as new as the sensor's own description,
so such a node loses its buttons.

**Not chosen.** *Pushing settings with a check on the node:* a check cannot tell a good address from a bad one. *Approving
each choice on the node:* that is the terminal again. *A second key for choices:* core would hold it as well.

**Cost of reversing.** Low: take the `[[option]]` blocks out and restart. Older versions ignore the blocks, the event type and
the extra keys in `remote.json`.

### ADR-0032: A camera that keeps sending the same picture reports a fault

**Accepted** (2026-12-24), experimental, off by default. Builds on ADR-0018 and ADR-0029 and changes no protocol. Part of item 5 of the roadmap.

**Context.** A camera, its driver or a stream can get stuck and send the same picture again and again. Pictures keep arriving, so the camera read as healthy and its zeros as a quiet day.

**Decision.**
1. *What is compared.* Once a second (monotonic clock), after the masks were blacked out, the camera adapter takes a checksum (CRC-32) of the picture and compares it with the last 64 different ones (`view.py`). 60 repeats in a row are a frozen picture, and 5 new pictures in a row end it. Pictures are counted, not time. Zones that the node masks are blacked out for this too: otherwise movement there could end a fault, and the report would tell when.
2. *When it is not judged.* A black picture is the same each time from a good camera as well. So a repeat counts only if at least 5% of the visible picture is neither dark nor overexposed and there is some detail in it. A video file or a simulated camera is never judged.
3. *How it is reported.* `poll` raises `PictureFrozen`, and the supervisor sends the usual `sensor.health` with the name of that class. Nothing in the protocol is new: an older core takes the report and shows "This sensor's adapter reported an error". The time is `not_watched` by the rules of ADR-0029. Newer cores name the cause `picture_frozen`.
4. *Counting goes on.* The source stays open and what was seen is sent. A check that raises an error is logged once by its class and counts as no check.
5. *Off by default,* for USB cameras too, and switched on in the node's own file with `view_checks = ["frozen"]`. **That a real camera in light never repeats a picture exactly has not been measured.** If one does, the check would mark good hours as not watched. The default may change after a measurement on a Raspberry Pi with a webcam. It is no setting the server can send: a stolen session could silence it (ADR-0010). Where the node has prepared choices (ADR-0031), the checks are those of the block that is chosen, so one without them ends them: write them into each.
6. *Network cameras* (`rtsp://`) need 300 repeats, because their encoder may send exact repeats of a still scene. That was not measured either.
7. *Kept in memory only:* the 64 checksums and three counters. They stay when the source is opened again, since the same stuck picture may come back, and go with `stop()`.

**What it cannot say.**
- When the picture froze: the report comes about a minute later (five for `rtsp://`), and that time still reads as watched. The report is not stamped back, because a healthy report made in between would then seem to end the fault.
- That a camera is stuck on a black, overexposed or flat picture, or in a loop of more than 64 pictures; or if the masks leave only strips that are narrower than about a thirtieth of the picture's height.
- That a camera recovered in the dark, if its black pictures are all the same: the fault then stays until there is light.
- The cause, if the camera was already reporting another fault: the node reports only the first and the fifth failure in a row, so the older cause stays on the list. The time is not watched either way.
- That a camera is covered or was moved: see ADR-0035.

**Rejected.** *A difference below a limit:* a quiet night is below any limit. *Comparing with the last picture only:* a driver that repeats a few buffers is missed. *Reading the time in the picture:* it may be masked, and needs text recognition. *Opening the source again by itself:* it loses the tracks if the alarm is false. *A new key or state in `sensor.health`:* an older core refuses the whole report, and the camera would look silent.

**Tried.** Made-up pictures with random noise on the development machine, no camera and no Raspberry Pi. Median of 20 looks at a 1920x1080 picture on one thread (i9-12900H, load about 8): 1.4 ms for a new picture, 2.5 ms with a mask; 3.8 and 5.2 ms for a repeated one. That is once a second, so at most about half a percent of a core there. Not measured on a Raspberry Pi. The reports of a made-up frozen hour were also given to the core of 78a4267 (before ADR-0029): it accepted all 33 and showed `adapter_error`.

**Cost of reversing.** Low: remove `view_checks` from the node's file. Nothing is stored.

### ADR-0033: A token for a tool only reads, and every route is shut to it unless it is opened

**Accepted** (2026-12-24), built, experimental: `signalweave_api/tokens.py`, `static/signin.js`.

**Context.** A tool of the site that wants the figures needed a person's password, and with it got all that this person may do.

**Decision.**
1. *A route opts in.* `reads(role, events)` stands beside `require(role)` and is on 16 `GET` routes. `require` answers 401 to every request with a
   token, so a route that is added later is shut without anybody thinking of it. `reads` refuses a token for any other method.
2. *A token has a view, not its maker's role*: viewer (default) or operator, never admin. All filters of that role apply, because the route gets the same
   role as from a person. Single events are a separate choice, off by default: with them a token is in effect an export.
   Without them no answer holds an event of what happened there, nor its time. So the alert history and the radio measurements need that choice; the
   sensors are judged by their own health reports; and the storage figures leave out the number of events of each kind. What a camera
   says of its view (ADR-0035) is told by whole hours, because the end of a dark view is when a light was switched on. A test adds events of every
   kind and looks for them in every answer.
3. *A request with a token is judged by the token alone.* A cookie beside it is ignored, and signing in with one is refused. Storage faults are told
   to it in the short words for strangers.
4. *Random, shown once, stored as SHA-256.* A slow hash guards weak passwords; 256 random bits need none. Only the header is read, because addresses end up in
   histories and logs.
5. *It ends*: after 7 to 365 days, when revoked, and with its maker's password, role or account. The row keeps the salt of the maker's password. A new password
   has a new salt, in older versions too, so one comparison covers all of these. One whose making lies more than 5 minutes ahead is refused, or a token
   made with a wrong clock would be good for longer than a year. What is over is deleted by the API at its regular looks, and only if it was over at the
   look before as well, 5 minutes apart after a start and then an hour: a clock that is wrong for a moment deletes nothing, and one that stays far
   ahead for two looks can delete good tokens, which shuts and never opens.
6. *One answer* for unknown, ended and revoked. No lock after wrong tokens: guessing is hopeless, and behind a container's port one tool with an old token
   could lock out all others.
7. *The audit log says little, but not nothing*: the first use and the first refusal of a token from an address each UTC day, 5 addresses at most for
   each; all unknown tokens count as one. A report read with a token is recorded once a day. If the record cannot be written, that request fails, but not
   `/api/attention`, which names the full disk. A refusal does not wait: it is recorded beside the answer, one at a time for each token
   and for all unknown ones together, because anybody can send wrong tokens. What was recorded is marked after the record: a crash between the two gives a second
   record, never none. The accounts are never locked while a use or a refusal waits for core. Creating records first and then stores; revoking revokes first
   and then records, and a record that failed is made at a later look (`Tokens.tell`), however late.
8. *New tables only.* With one more column in `users` the released version could not change a password, and its snapshot tool would refuse the file. Copies
   leave tokens out, as they do sessions: a restored copy must not bring back a revoked one.
9. *A viewer's token can be limited to places* (experimental), chosen when it is made, among those that viewers are shown then, and never changed. They are
   its own, not an account's. It reads what both a token and a limited account read (ADR-0041 9): `/api/events`, the history and its choices, `/api/range`,
   the summary, digest, progress card, report and the alert history, with the same single-event and time-zone rules as any token. `reads` answers 403 on every
   route that is not opened to limited accounts, and `require` 401 as before. `/api/alerts`, `/api/me` and `/api/first-run` take no token at all.
   *No change may widen such a token:* its places are a new table, `token_places`, and the stored hash is SHA-256 of `limited:` and the secret. A version
   without the table compares the plain hash and answers "not valid", as does this one if the rows are gone; a plain token that has got rows answers so too.
   The mark has a character that a secret cannot have. As for accounts, this guards against ignorance and damage, not against a person who has the file.

**Rejected.** A list of forbidden routes: a new one would be open. JWT: cannot be revoked without a list, and then has no advantage. Tokens for every user:
nobody asked, and nobody would look at the list. A token that never ends.

**Limits.** A token reads what it was made for from any address until it ends. The rate limit is in memory: a restart begins anew. A clock that is set back wakes
an ended token, not a revoked one. A token made with a clock ahead is good again once that time comes, unless it is revoked. The totals tell the hour of
past arrivals, and after a single visit how long it stayed; they are live, so a tool that asks often sees about when one more was counted, and about when the view of a camera
began to be dark or blocked. Only the site's
time zone is given without single events, and the last days begin on its hour: hours that begin at other minutes, or a period that moves by
the second, would narrow that down. If less is kept than the days asked for (90 as delivered), the figures begin where the data does, and
that moves by the second. The address in the log can be a gateway's. Revoking on the command line is audited as done by a command on the server; a
record that could not be written is made by the API at a later look. The fixed metrics token is no token of this kind: it does not end and is not revoked
here, only its first use from an address each day is recorded (`metrics.used`, at most 5 addresses), beside the answer.

**Cost of reversing.** Low: drop the module, the card and the two tables. Tools that use tokens then stop.

### ADR-0034: A second step at sign-in is a code from an app, and only the session check knows about it

**Accepted** (2026-12-24), built, experimental: `signalweave_api/secondstep.py`, `static/signin.js`. No real authenticator app or phone has been tried.

**Context.** A password that somebody else learns was enough to sign in as an admin. The server is reached by a LAN address with a private CA, and has no
way to send a message.

**Decision.**
1. *A code from an authenticator app* (TOTP, RFC 6238: SHA-1, 6 digits, 30 seconds, a key of 160 bits), with the standard library alone. The step of now, the one before
   and the one after are taken. Eight recovery codes of 80 random bits, each good once, for a lost phone or a wrong clock.
2. *Off until somebody turns it on.* Everybody can do so alone. An admin can ask it of admins or of everyone; the rule is `nobody` as delivered. Who has to have
   one and has none sets it up at the next sign-in, before there is a session.
3. *One place decides which sessions count*: `AuthStore.session`. If the account has a second step, or the rule asks for one, only a session marked in the
   table `stepped` counts. It does not matter who made the others or when: this version before, or an older one during a rollback. Every route goes through it.
4. *No half-finished sign-in is stored.* The page sends name, password and code together. What is missing is said only after the right password, as `need`.
5. *A code works once.* Each used step is stored by itself, and the insert decides between two requests at the same time. "Only a later step than the last" would have
   locked everybody out for a year after a clock that was a year ahead, and with an exception for that, a clock that is put back would have made used codes good again.
6. *Tries are counted for each account*: 5 wrong codes in 5 minutes, 20 in a day, stored before anything is compared. The right password does not touch the count.
   Recovery codes are not held up by it, so whoever knows the password can block the app's codes, but not the owner. A new password clears the count.
7. *No session without its record.* The use of a code and the session are one transaction of the accounts, and the audit records are written before it is saved: if the log or the disk is
   full, there is no session, and the code is still good. So no recovery code is lost to a full disk. They are two databases, and core saves first: a crash just then can leave a record of
   something that did not happen. For sign-ins with a second step and for changes to one it is never the reverse; a sign-in with the password alone is recorded after its session is saved, as before. The price: while such a sign-in waits for core, other sign-ins wait too, about 20 seconds at most.
8. *Whatever asks for the password again asks for a code too* (`confirm_person`): tokens, all changes to second steps, and a choice or a revert that starts a real sensor (ADR-0031). A caller that passes no code is refused.
   What can be refused for another reason, such as the name of a token, is looked at before.
   Whether the sensor's change can be queued is tried before, so that a refused one uses up no code. The code is taken out of the request there, as the password is.
9. *Raising the rule takes an admin whose own code from the app fits.* That shows that the server's clock is right and that one admin gets in.
10. *Ways back*: a recovery code; another admin; `second-step-off` and `second-step-rule` on the server, where the databases can be read anyway. A new password
    does not remove the second step.
11. *New tables only*, as in ADR-0033. Copies keep second steps, recovery codes and the rule, and leave out sessions, tries and set-ups that were not finished.

**Rejected.** Security keys (WebAuthn): they need a domain name and a certificate that the browser trusts. Codes by mail or SMS: outside calls. A QR code: some 200 lines or a
library, for something done once per person. Encrypting the keys: the key for that would lie in the same backup, and losing it would lock everybody out. A half
session after the password: an older version would take it for a whole one. Days of grace after the rule is raised: it would look active and not be.

**Limits.** It does not resist a false page that passes the code on at once. The server can read the keys, so whoever copies `auth.db` has the second step, but still needs the
password. **An account without one can be taken over by whoever knows its password, by turning it on**, whatever the rule; before, knowing the password was the same as having the account, but the
owner could still get in. The way back is a new password and then a reset. A lost phone takes two recovery codes, one to sign in and one to make eight new ones, of which one changes the phone: signed in with the last one, a person cannot
make new ones, because a session alone must not be enough for that. **An older version does not know it and takes the password alone**; the rollback
says so. API tokens have no second step and go on when it is turned on. A session that is open already is not asked again until it ends.

**Cost of reversing.** Low: `second-step-rule nobody`, drop the module, the window and the seven tables.

### ADR-0035: A camera says when its view looks blocked, too dark or moved, and that is a note, not a gap

**Accepted** (2026-12-24), experimental, off by default. Builds on ADR-0010, ADR-0018, ADR-0029 and ADR-0032. Part of item 5 of the roadmap.

**Context.** A camera with something in front of its lens, or that was turned away, goes on reporting itself healthy, and its zeros read as a quiet day. After a move the privacy masks may also cover the wrong place, since they stay where they were in the picture. Unlike a frozen picture, both are judgements about a scene, and nothing was measured on a real camera.

**Decision.**
1. *What is compared.* Once a second the node makes the masked picture 160x90 cells small and takes the strength of the edges in each (`View` in `view.py`). The first ten minutes in a row that match each other are the reference. While the view matches at no shift, a tenth of the present minute is mixed in every hour, so that the seasons and a car that stays are followed.
   - *Too dark:* a mean brightness under 12 of 255 for 10 minutes. A lens cap and an unlit night cannot be told apart.
   - *Blocked:* at least 60% of the tiles (16x9) that had detail have under a quarter of it left, for the light there is, for 10 minutes. The strongest tiles are compared with the strongest, wherever they are, so a camera that looks at another place with as much detail is not called blocked. One that was turned to a plainer view is (the sky, a wall; in made-up scenes also half a picture upwards), and nothing tells it from a cover. So the text of the advisory names the masks first.
   - *Moved:* once a minute, the outline of that minute is correlated with the reference over all shifts of up to a quarter of the picture. Moved is a good match at a shift of 3 cells or more that is clearly better than the one in place, at the same shift for 10 minutes in a row.
   - *Looks different:* a match nowhere, for an hour in light like that of the reference, or for a day's worth of minutes in any.
   - A dark or blocked picture is not compared. Each ends after 2 or 3 minutes without it. What had begun to be counted when it got dark or blocked begins again after it, and a fault that lasts beyond such a time is dated from its end. The looks are counted, not the time: with under one picture a second all of this takes longer. All limits are first values from made-up pictures.
2. *Masks.* Masks, and zones that the node masks, are blacked out, and two cells beside them are left out too. So nothing that happens there changes a number, and their edges, which stay in place, do not hold the match. With under 35% of the picture left the answer is `not_checked`; so it is with "blocked" switched off after 10 minutes in which there was nothing to compare.
3. *What the reference could reveal.* It holds no brightness or colour of any place, but how strong the edges are in 14,400 cells: a coarse line drawing of the lasting scene, from which one could tell a house, a fence, a door, perhaps a parked car, and so the property. People, cars and plates that pass fade in ten minutes, and none could be recognised at that size. It is therefore treated as a picture would be: it lives in the memory of the camera process only, is never written, sent, logged or put into an error, and goes with `stop()`.
4. *A restart* loses it, and the view that is found then is taken as right. A move while the node was off is not noticed. A form that cannot be turned back (hashes, random projections) would not tell a shift, and would call other light another view.
5. *A person accepts a new view* by saving the zones of the camera or switching it off and on, both of which exist and are audited. Zones that the node applies again at its start do not count. Saving zones while the view is blocked accepts nothing: there would often be nothing to learn, and nobody could tell a cover from a plain view. Switching the camera off and on does end it.
6. *How it is reported.* A new event type `sensor.view`, with a word of a closed list, how long it has been so, and whether the view was learned anew. On a change, at most every 10 minutes, and hourly. A fault that began and ended between two reports is sent with the next one, stamped with its end, unless the camera is switched off before that. No score, shift or brightness. It is held back while the supervisor waits to see whether a fault of the camera is over, because any event would mean that it is.
7. *What core makes of it: notes.* `coverage()` gets `notes`: from when to when which cameras said so, in time that was watched. No state, time, count or typical hour changes, because the judgement is not proven. They are worked out from the stored reports each time, so late ones correct them. A report speaks until the next, or until the camera is started again or another prepared one is chosen, but at most 75 minutes, and reaches back by the time it names, at most a day. They are shown beside the figures, in the export (`coverage.note`), the report (`view_notes`), the digest and the walk test.
8. *Advisories* `view_blocked` and `view_moved`, not problems of the needs-attention list, so no alert or message is sent. The dark has none. Like a note, one ends when the camera is started again. They count in the number of advisories, and so in Home Assistant's `Needs attention`.
9. *`view_taken`* among the changes of the setup says that a camera which had been moved or blocked took its present view as right. "Blocked" counts because a restart ends it also for a camera that is still covered or turned to the sky, and nothing else would say so. Where so little is left to see that nothing can be learned, the view reads as `not_checked` and there is no such entry. Operators only.
10. *Viewers* read the notes and the advisories of cameras that show them at least one zone, and of no other. The events are for operators. For viewers, and for tokens without single events, a note is widened to whole hours of the site's time zone and clipped to the period asked for, also when the period is a minute. In a zone whose clocks change by half an hour (Lord Howe) the hours of that one day can be off by the half. Who asks often still sees about when something changed.
    *Consent and Forget.* The reports are made from the picture, so they are refused once the consent for the camera has ended, and Forget removes them for a time or a camera. They name no zone: Forget by zone leaves them and says so.
11. *Versions.* An older core refuses the event and records that under the type `unregistered`, which no figure counts, so its counts and its "watched" stay as they are. An older node sends nothing, and nothing is said of its view. A core that is set back keeps the stored reports and makes no notes of them, but it takes one for a sign of life of its camera and lists them among the events for viewers too: delete `sensor.view` first if that matters.
12. *Off by default,* for each check alone, in the node's own file. As in ADR-0032 the server cannot send it. But on a node with prepared choices (ADR-0031) an admin can choose another block, and the checks are those of that block: a choice can end them or begin them, as far as the person at the node prepared that. **Another choice begins anew:** it is another object with nothing learned, also if the former camera is chosen again, and what was said of one choice (a note, an advisory, that it had been moved) ends where core is told of another. An error in a check is logged once by its class; counting goes on. After 10 looks in a row that failed it reads as `not_checked`, and the view is learned anew, which is reported as `error`. Fewer change nothing, so that one error does not make a moved view the right one.

**What it cannot say.**
- That a camera is out of focus; that it was turned or zoomed by very little (a turn of 2 degrees and a zoom of 1.05 still matched); that a mask no longer fits.
- That a camera was already covered or wrongly placed when it learned its view, or that it sags by less than a cell at a time: the reference follows that.
- What it is that covers it: a cover, fog and a van look the same. Black tape reads as "too dark".
- That a scene really changed: building work, or a van that stays for over an hour, can read as "looks different".
- That its reports were deleted: a deletion that reaches only `sensor.view` takes the notes with it and leaves the counts and "watched" as they are, also one with Forget (`views_only` in its record). The audit log has it.
- With only one of "blocked" and "moved" on, what the other would find: "ok" speaks for the checks that are on.
- Anything of a camera that turns by itself: leave "moved" off for it.

**Rejected.** *A new key or state in `sensor.health`:* an older core refuses the whole report, and the camera would look silent. *A quality flag on each event:* an older core drops the count. *Reporting a fault, so that the time is not watched:* on an unproven judgement this would take good hours out of the figures. *Feature points or a neural embedding:* they keep more of the scene. *Sharpness by itself:* it depends on the scene, and noise at night raises it. *A picture or the outline on disk:* see 3.

**Tried** with six made-up scenes, with and without two masks (2026-12-24, one workstation, no camera; `tests/view_scenes.py`), one minute of pictures at a time:
- *No false alarm* in any minute with passing cars, a shadow that moves, a quarter and a tenth of the light, infrared, infrared with headlights, falling snow, rain, half fog, blur and settled snow.
- *A person who covers 45% of the picture* matched in 6 of 6 without masks and in 1 of 6 with them; the others count as "looks different" only after an hour.
- *Covered* (grey, nearly black, white, thick fog): 69 to 100% of the tiles had lost their detail, so all were over the limit of 60%. A person who covers 80% reached 49 to 55%.
- *Shifted* by 2 to 20%, also at dusk with cars and in infrared: 84 of 84 found as moved.
- *Turned by 60% of the width, turned by 5 degrees, zoomed by 1.1:* mostly "looks different", which needs an hour.
- *Cost* on the workstation, one thread, 1920x1080: 2 ms a second for the look without masks and 7 ms with one, and 3 to 6 ms once a minute for the comparison. Not measured on a Raspberry Pi.

A made-up scene is a drawing with noise. These numbers say that the code does what was meant, not how a camera in a street behaves.

**Cost of reversing.** Low: remove the words from `view_checks`. Stored reports expire after 90 days, and a core that does not know them ignores them.

### ADR-0036: A track is also looked for where its own speed leads

**Accepted** (2026-12-24, by the owner, with the rule about doors as built: whoever comes back out within 5 s counts as two), built, experimental.

**Context.** The tracker gave a detection to a track only if it overlapped the last box. Somebody who passes sideways is narrow and moves far between two
pictures: one missed detection ended the track, the pieces were too short to be confirmed, and the person was not counted.

**Decision.**
1. A detection is compared with the last box **and** with that box moved on by the track's own speed. The better overlap counts, with the same limit (0.2), the same
   kind, and the best pair first.
2. Speed is the mean of the old speed and the last step of the middle of the box, measured over at least 0.1 s. A clock set back leaves it as it was.
3. The box is moved on by at most 1 s, and only for a track that was seen in the last 1.5 s. After that only the last box counts, for 5 s in all, as before.
4. *A guess is checked.* If only the moved box fits, or somebody without a track is nearer to the last box, the detection ahead starts a track of its own that is not reported yet. It
   becomes the old one if it goes on at least half as fast, the same way (judged once a quarter of a box is due). Otherwise, or after 1.5 s, it is somebody else, and whoever stayed at the last
   box is the old one. Meanwhile the old track takes no other box. Nothing is told of a track that may be another one's. Once that
   is settled, its sightings are gone through one by one on the track they belong to, each with its own time and box, as if that had been known at once: also for the rules about feet
   below the picture, so a private zone in which either piece was seen stays private. That holds for who is judged to be somebody else as well: the judgement can be wrong, so he begins with the
   zones in which the feet of the old one were seen, and with his own feet cut off he is not guessed into another zone. Open guesses are settled, as they look at that moment, before the zones are
   changed (so nothing is told of a new zone before it existed) and when the camera is switched off or replaced (`SensorAdapter.last_events`).
5. *At a door that is reached sideways.* A track that moved by more than 0.25 of its box a second (taken over about 2 s, so that swaying is not walking), and was missing from the pictures for
   0.7 s, does not simply go on at its last box: that is a guess too, and any track that is in view goes first. Who moves back by a quarter of a box within a second is somebody else;
   everybody else there is the same one.
6. A box without height or width is no sighting. If a picture cannot be handled for any other reason, all visits end at the time they were last seen, the class of the fault is logged, and the
   tracker starts again with the next picture: one bad track cannot stop the counting. From the third such picture in a row on (pictures of nobody do not count) the fault goes to the health of the sensor. The log
   gets one line in ten minutes at most.
7. Speed is held in memory with the track and goes with it. It is in no event, log, file or preview. No new identity: one camera, one visit, nothing about looks.
8. The camera's `adapter_version` is 0.0.3. So the dashboard says that the software of the camera changed and that "Counts before and after may differ." A count check during the change has no result, and
   an older one says that it is about the old software (ADR-0030). Raise the version again with every change that moves counts.

**Tried, with made-up tracks only** (`scripts/tracker_cases.py`, 100 runs each with fixed seeds; "easy": boxes shake by 2% and 5% are missing, "hard": 5% and 15%).
Nothing here says how well a real camera counts. *Clean* means that every count is right and each person had one track of their own.
Mean of clean runs in 100, before / rules 1 to 3 only / now:

| Cases | 8 a second, easy | 8, hard | 5, easy | 5, hard |
|---|---|---|---|---|
| 48 that the rules were made with | 41 / 68 / 78 | 34 / 65 / 75 | 37 / 64 / 74 | 31 / 61 / 69 |
| 10 written later; the limits in 5 were then changed because of one of them | 25 / 46 / 69 | 18 / 41 / 63 | 16 / 37 / 60 | 13 / 34 / 51 |
| 4 written after that | 33 / 46 / 44 | 20 / 47 / 48 | 21 / 43 / 43 | 18 / 44 / 43 |
| 4 after the second review; the 2 s in rule 5 were chosen with one of them | 63 / 65 / 68 | 54 / 59 / 62 | 55 / 56 / 58 | 45 / 49 / 51 |
| 4 written last, nothing changed after them | 65 / 75 / 68 | 52 / 72 / 66 | 50 / 69 / 60 | 30 / 60 / 50 |

So where the cases had no part in the choice, rules 4 and 5 do not raise the share of clean runs over rules 1 to 3 alone, and in the last row they lower it (by the one case "in and out again" below).
What they do is miss fewer people (last row, 8 a second, easy: 29 against 2 in 100 runs) and count more twice (2 against 28). At 2 a second it is 18 / 25 / 27 (easy), at 1 a second about 10
throughout: nearly everybody who passes sideways is still lost there, because the first two boxes must overlap before there is a speed.

Single cases at 8 a second, before / now:

| Case | Clean, easy | Clean, hard | Missed, hard | Double, hard |
|---|---|---|---|---|
| Walks across in 5 s | 98 / 100 | 79 / 100 | 12 / 0 | 9 / 0 |
| Walks across in 2.5 s | 40 / 99 | 10 / 85 | 90 / 15 | 0 / 0 |
| Two pass each other at the same height, 5 s | 0 / 85 | 0 / 72 | 0 / 0 | 50 / 7 |
| Two side by side, one almost covered | 0 / 9 | 0 / 28 | 155 / 60 | 0 / 0 |
| One close behind another | 40 / 99 | 5 / 99 | 73 / 0 | 6 / 0 |
| One stops, the other goes on | 7 / 100 | 1 / 89 | 74 / 1 | 1 / 0 |
| One turns back into the one behind | 3 / 27 | 4 / 22 | 14 / 36 | 41 / 5 |
| Six people, both ways | 0 / 58 | 0 / 19 | 0 / 18 | 316 / 27 |
| Through two zones that touch, two people | 0 / 84 | 2 / 63 | 155 / 66 | 2 / 0 |
| Hidden for 1 s | 4 / 100 | 15 / 95 | 0 / 0 | 85 / 5 |
| Hidden for 3 s | 5 / 5 | 12 / 12 | 0 / 0 | 88 / 88 |
| Stops just as he is hidden | 95 / 93 | 92 / 88 | 0 / 0 | 8 / 12 |
| Walks on for 0.4 s, stops, hidden for 1.4 to 2.9 s | 11 / 8 | 29 / 11 | 0 / 0 | 71 / 89 |
| The detector fails in bursts | 66 / 92 | 46 / 90 | 51 / 10 | 3 / 0 |
| Stands and sways, the detector fails in bursts | 94 / 92 | 82 / 83 | 0 / 0 | 19 / 20 |
| Paces to and fro, the detector fails in bursts | 5 / 7 | 2 / 5 | 0 / 0 | 304 / 283 |
| One in at a door, another out the same way, 2.5 s | 0 / 98 | 0 / 94 | 99 / 7 | 0 / 0 |
| One in, another on in the same direction | 2 / 2 | 0 / 1 | 108 / 103 | 0 / 0 |
| In and out by a slanting way | 1 / 1 | 6 / 6 | 93 / 94 | 0 / 0 |
| In at a door 8 to 14 m away, another out, in perspective | 0 / 14 | 0 / 15 | 100 / 85 | 0 / 0 |
| A minute at a busy door | 0 / 7 | 1 / 7 | 403 / 281 | 0 / 1 |
| One goes to a door and comes out again (one person) | 100 / 0 | 83 / 3 | 0 / 0 | 17 / 97 |
| Another appears 0.3 further on, both fast | 0 / 0 | 6 / 1 | 51 / 106 | 9 / 0 |
| A false box ahead of a walker for 0.6 s | 5 / 98 | 14 / 95 | 15 / 0 | 39 / 5 |

**Do counts go up or down?** Both. Counted for each 100 people, before / now:

| | 8 a second, easy | 8, hard | 5, easy | 5, hard |
|---|---|---|---|---|
| One alone, across in 2.5 s | 40 / 99 | 10 / 85 | 0 / 1 | 0 / 4 |
| 4 people a minute | 100 / 98 | 99 / 100 | 106 / 81 | 111 / 86 |
| 12 people a minute | 101 / 93 | 134 / 94 | 156 / 92 | 176 / 99 |
| 30 people a minute | 113 / 86 | 135 / 90 | 158 / 113 | 162 / 121 |

The net count hides who is missed, because people counted twice make up for them. The same sites, missed and counted twice for each 100 people, before / now:

| | 8, easy: missed | double | 8, hard: missed | double | 5, easy: missed | double | 5, hard: missed | double |
|---|---|---|---|---|---|---|---|---|
| 4 people a minute | 12 / 4 | 12 / 2 | 14 / 2 | 13 / 2 | 16 / 20 | 22 / 1 | 19 / 16 | 30 / 2 |
| 12 people a minute | 8 / 7 | 10 / 0 | 0 / 7 | 34 / 1 | 1 / 13 | 57 / 5 | 1 / 8 | 77 / 7 |
| 30 people a minute | 3 / 15 | 15 / 0 | 0 / 10 | 35 / 0 | 0 / 3 | 58 / 16 | 0 / 1 | 62 / 22 |

**At a busy place more people are missed than before**, in exchange for far fewer counted twice. For 30 a minute at 8 a second, hard, an independent review found
5 / 305 people missed and 1055 / 9 counted twice in 100 runs.

Up where people pass quickly and alone. Down where several are in view: broken tracks were counted twice there, and that often hid those who were missed. With rules 1 to 3 only
it was 58 to 104 at 30 a minute.

**What is worse than before.** The owner chose the rule about doors knowing its price (the point about one person at a door); cameras with a protected zone are not affected by any of this, see below.
- *Busy places:* more people are missed, see the table above (up to 15 instead of 3 in 100).
- *Without a protected zone* whoever appears beside or ahead of somebody may be the same person, so with the feet cut off he is not guessed into another zone than the feet of the first were seen in. If he is somebody
  else, that other zone misses him until his feet are seen there.
- *Who walks in, stops and walks on* is counted twice more often at low rates. An independent review found clean 85 / 67 at 5 a second, hard, and 98 / 84 at 3 a second.
- *One person who goes to a door and comes out again the same way* within 5 s was one visit and is now two (clean 100 / 0 at 8 a second, easy). The boxes are the same as when another comes
  out, so rule 5 cannot tell; the same holds for who turns round behind a pillar.
- *Who walks on a little and stops out of sight* is counted twice more often: clean 34 / 11 and 74 / 19 at 5 a second. Before, one of the two pieces was often too short to count. The same for who is
  hidden for 2 s and walks on: an independent simulation found clean 36 / 10, the case here 47 / 40 at worst (3 s, 5 a second, hard). Who stops just as he is hidden loses less (93 / 81 at worst).
- *Who stands, and walks off while he is hidden:* clean 73 / 60 and 68 / 60 at 5 a second; no change at 8.
- *Another who appears further on, going the same way as fast,* is taken for the one who left (missed 51 / 106 at 8, 103 / 133 at 5 a second, hard).
- *One who turns back into another* (missed 35 / 51 at 5 a second, hard) and *six people both ways* (missed 0 / 15 to 0 / 18, but double 316 / 27 and more).
- *Two who disappear behind a pillar* are counted twice more often (9 / 27) at 8 a second, easy. *Two in and one out* at 5 a second, hard: missed 15 / 57, double 58 / 0.
- *A false box that flickers beside the path* is counted more often as a person of its own (81 / 96), because the walker's track no longer takes it over.
- *Pacing to and fro* is mostly counted too often even more than before. With a detector that fails in bursts, counts too many for 100 people: 237 / 243 at 8 a second, easy, 304 / 283 hard,
  269 / 279 and 280 / 293 at 5, 300 / 312 and 308 / 333 at 3. An independent simulation found 13 to 24% more extra counts with outages, and 28% more at 5 a second with a poor detector.
- After a single fault of the tracker everybody who is in view then is counted a second time, because all visits have ended.
  A fault that comes and goes never reaches the health of the sensor, and each time all visits end.
- After a guess an entry is told later than before, with the right time in it: usually by up to 1.5 s, at low rates by up to about 2.2 s.
- With 50 in view the tracker took about 7 ms a picture instead of 4 ms (median, very busy development machine, not a Raspberry Pi).

**A camera with a protected zone follows nobody by speed.** If one of its zones is in `masked_zones`, or if it runs as an isolated plugin and so is not told which are, tracks are paired as before 0.0.3: by the
last box only, without guesses (one switch, `Tracker.guess`). Tracks that live longer told of more people in such a zone under the name of the zone beside it, whenever the lower edge was found wrongly. Two rules are
left for it. Whoever has the feet cut off gets no new zone, as before 0.0.2. And if the feet were seen in the protected zone before the first entry, the last sighting alone does not decide for another zone: they
must be there for as long as a change of zone takes (3 sightings, about 1.8 s). Into the protected zone itself the last sighting is enough. An isolated plugin applies this rule between any two zones.

So nothing of what is better or worse in this decision holds for such a camera, but this does. Made-up scenes in which somebody was told of in the zone beside the protected one, before / now:

| Real feet in the protected zone | 8 a second | 5 a second |
|---|---|---|
| 0.02 inside, lower edge shaken by 3%, of 300: across in 5 s | 16 / 0 | 9 / 0 |
| The same, stands 30 s | 205 / 29 | 183 / 17 |
| The same, paces 20 s | 288 / 116 | 275 / 89 |
| Below the picture, 30% of the boxes only the upper body, of 200: across in 5 s | 61 / 61 | 29 / 29 |
| The same, stands 30 s | 62 / 62 | 71 / 71 |
| The same, paces 20 s | 198 / 198 | 195 / 195 |
| The same with 10%: across in 5 s, stands, paces | 28 / 28, 21 / 21, 95 / 95 | 11 / 11, 19 / 19, 137 / 137 |

Across in 2.5 s: none, before and now. If the feet are never seen in the protected zone, nothing tells such a box from somebody in the zone beside it; it is as before. With the names known there was no scene with
such an entry that had none before (more than 30 000 scenes). An isolated plugin had some, though fewer in all than before (an independent review: up to about 8 in 100 in the worst case tried, 79 of 38 400 in all, with 7889 / 4856 scenes that had such an entry at all): it does not know that the zone it holds back is the protected one, so the
margin of that zone does not hold the track yet. In all it was fewer there too (205 / 41).

The price, people who are really in a public zone of such a camera and are told of there, of 300, before / now:

| | 8 a second, 1% | 8, 3% | 5, 1% | 5, 3% |
|---|---|---|---|---|
| Walks out of the protected zone, 5 s in all | 188 / 172 | 45 / 18 | 117 / 86 | 15 / 6 |
| The same in 3 s | 71 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| Walks across 0.02 beside the zone, 5 s | 251 / 225 | 59 / 7 | 187 / 171 | 22 / 2 |
| Crosses two public zones, 5 s | 280 / 280 | 81 / 81 | 189 / 189 | 32 / 32 |
| The same, isolated plugin | 280 / 272 | 81 / 48 | 189 / 150 | 32 / 20 |

**Who walks out of the protected zone and is gone within about 3 s is not told of in the zone beside it.** Who stands or paces beside the zone is told of as before if the lower edge is found well. If it is
shaken by 3% fewer are: in the worst case the review tried, 64 instead of 142 of 200 who stand right beside it. People who pass quickly are still mostly missed there.

**Doors far away.** Rule 5 is for doors that are reached sideways. At the back of the picture somebody hardly moves and only grows or shrinks, and it helps little: clean 0 / 14 easy and 0 / 15 hard
here, 0 / 6 and 1 / 12 in an independent simulation.

**`motion`** has a speed too. With the real `MotionDetector` on 60 made-up films each, before / now: one passer 1.00 / 1.00 events at 8 a second and 0.87 / 1.00 at 5, two 1.85 / 1.88 and 2.18 / 1.80,
five 3.53 / 4.25 and 5.88 / 4.78. Without speed for motion the numbers were those of before. A box that only grew on one side gives a false speed, but rule 4 finds that nothing moved.

**Rejected.** *The last box first, and the speed only for what is left:* two who pass each other are then swapped as often as before, and four times in five a
false box ahead still counts as a person. *Joining at once when only the moved box fits* (rules 1 to 3): somebody new just ahead of one who left inherits the visit, the dwell time and the zone.
*No last box after 1.5 s for one who walked:* as good at doors, but who stops out of sight is then clean in 13 runs of 100 instead of 95. *1 s instead of 0.7 s in rule 5:* who comes out
after a second is missed much more often. *The momentary speed in rule 5:* somebody who sways before a bad detector was then clean in 26 runs of 100 instead of 92. *The last place of a lost track before the
tracks in view:* who paced for a while or walked past there was split. *A shorter time for the speed* (0.02 s): at 30 pictures a second, hard, 57 clean instead of 63; 0.2 s is no better than 0.1.
*Knowing people again by colour or looks:* AGENTS.md.

**Limits.** Made-up boxes are not a detector: size, shake and gaps are guesses. A count check (ADR-0030) at a real camera, before and after, is still to be done.
A clock that is set back while somebody is in view can still lose an exit, as before (431 / 539 of 6000 made-up runs). Guesses are not the cause: without them it was 537; the tracks last longer.

**Cost of reversing.** Low: compare with the last box only, and raise the version again. Nothing is stored.

### ADR-0037: A node changes to a version that is already on it, and comes back by itself
Built (2026-12-24), experimental, off by default. **Widens ADR-0010**, which the owner agreed to (2026-12-25). Tested with a stand-in for
systemd, and once each on a Raspberry Pi 5: forward, back, a version that does not start and one that delivers nothing ([measured](../research/HARDWARE-BENCHMARKS.md)). **Not tried there: a
power cut, a reboot, a long queue.**

**Context.** A new version of a node, and the way back, needed a terminal (ROADMAP.md, item 3). A node that does not come back after an update
is out of reach for the dashboard, so the change has to undo itself.

**Decision.**
1. *Off unless the node was installed with `--remote-updates`*, which needs its command key. It stays on until `--no-remote-updates`. Without it the
   node reports no version, takes no such command, and has no second unit.
2. *Nothing is downloaded.* A person brings a version from a terminal (`--stage-only`) and it is only stored. The dashboard can name that one or the one
   before. A command is `{"release": {"from", "to"}}`, alone, each `src-` and 12 hex digits. `pi_deploy.py` makes that name from a checksum; a name that a person
   gives with `--release` is not compared with the content. It names both ends, so one that comes late, or
   twice, does nothing.
3. *A second user unit carries it out*, `signalweave-switch-<node>`: the node cannot replace itself. The node writes `switch.json` and starts
   that unit, which runs a copy of the working version's own installer. The main unit is unchanged to the byte. The unit has the rights the node's
   account has already, and it runs at each start of the machine to finish what was cut off.
4. *While the new version is tried, `current` stays at the one that worked.* That the other is on trial says a small file in the account's directory in memory
   (`XDG_RUNTIME_DIR`), with the number of this start of the machine. So the way back needs no write to the disk, which can be full or read-only by then: the file
   is deleted and the unit started again. After a reboot in the middle of it the old version starts by itself. `current` moves only when the new one has proved itself. How far it is, is in
   `switch.json`: `asked`, `trying`, `delivered`, `done`, or `returning`, `went_back`. After a kill it goes on from there. A version that is
   interrupted twice is given up, and one that a reboot interrupted at once. An account without such a directory is refused.
   *If the second unit is told to stop* (SIGTERM, SIGINT or SIGHUP), systemd takes that for a clean end and would start nothing again. So it ends the trial, orders
   systemd to start the node, and ends; it does not wait, because systemd first lets a unit end that is being stopped. The node then starts that unit again, which finishes the way back.
   A new version that was confirmed already stays. The same holds for a person's command that ends a switch and is cut off.
   *A person who stops the node itself during a trial* ends the trial, and the old version is started: from here that looks the same as a version that ended by itself. To keep it
   stopped, stop it again afterwards.
5. *A version is good once the server has confirmed an event that this version made*, within five minutes by the monotonic clock, *and the same process has gone on
   running for 30 seconds*. That it is the same process, and which version it is, is asked before and after the queue is read. The queue numbers its events, so
   "made since the switch" is a higher number. The plan had the time of the confirmation: a Pi without a clock battery can start with a wrong time,
   and an old confirmation would then have passed for a new one. The number is read after the old version has ended, so what that one still told
   while it stopped (`last_events`) is below it: the new version sends it, but it proves nothing. (That a stop puts it into the queue is new for every node, with or without `--remote-updates`.) If the program stops during that time, or if the queue is
   set aside as damaged and its numbers begin again, the old version comes back at once.
6. *Only between versions that read the same files*: each has a number (`STATE_FORMAT`), raised when a file changes its meaning or an older version would ignore
   a setting that limits what is collected. Others need the terminal, where a person sees what happens. It is 2 since the lines (ADR-0038): a version
   before them drops the lines from `remote.json` at its next command, also the empty list that took away those of `edge.toml`, and they would be counted again later.
7. *Before each start of the new version* its `STATE_FORMAT`, the checksum of the Python and JSON source files of both versions and the `edge.toml` are checked, also when the switch goes on after an
   interruption. The installed packages are not covered. A new version with other files among its sources, such as a compiled module, is refused.
   If a check fails, the old one stays or comes back. The installer that carries it out is checked before the node says "applied", and a switch that has not begun after five
   minutes is given up. Until then the node asks systemd for the second unit once a minute: one refusal can be a busy moment.
8. *Settings.* `edge.toml` is not touched. If the new version did not work, a prepared choice that fell back in the crash is on trial again. Nothing else in `remote.json` is put
   back, so a sensor that was switched off meanwhile stays off. If that file is gone, it comes back as it was seen last: it is read every two seconds during the trial. So what was switched off since stays
   off, and a command that was answered since is not accepted again (one from the last two seconds could be). The number of the last command is believed only up to a day after the
   switch was asked for, because a command lives no longer: a number that a broken version made up would have the node refuse every new one. Only a command
   changes what is on or off: whatever was off before the trial or during it is off afterwards, unless that number has gone up so and the sensor is now on by name, whether the file is gone or a broken version
   rewrote it. Commands at a terminal have to wait during a switch and do not write this file. Nothing else is corrected in a file that is still there, also not a number that is too high. The record of crashes is cleared at each change, or the node would wait up to
   five minutes before it starts the other version.
9. *In the API*: admins only, the password again (and a code, with a second step: ADR-0034), audited, and only what the node has reported. Shut to API tokens (ADR-0033). A switch that waits is dropped when an "off" goes ahead of
   it, and is not sent again by itself. "Applied" means that it has begun; how it ended is in the node's next report.

10. *Together with installs that are received and cleared* (ADR-0039). Until a switch is finished, both its versions count as in use: they are not cleared, not counted as room and
   not made again, also in the seconds in which the unit was killed and nobody holds the lock. `--stage-only` is refused then, because it can hold the lock for minutes while the node
   is stopped; any other command of a person ends the switch first. A version gets the mark `ran` when it has proved itself, not when it is tried. So one that failed can be made again, if it is
   damaged or has files that did not come with it, and is offered as before. The offer (`staged`) is taken away before the version is deleted and comes back when it is whole.
   An install hands its lock to each program that it starts; a switch does not, because one that hangs would keep the next run of the unit waiting. Whether the sources are whole is asked in one
   way everywhere: the checksum in the version's record.

**Rejected.** Switching inside the node's own process: it would have to survive its own end. A change of the main unit (`OnFailure=`): existing installs would differ. Downloading a
version: it needs a signing key and a source, which is a decision of the owner.

**Limits.** "It delivers" is all that is checked: a version that counts wrongly passes. A node that cannot reach the server for those five minutes goes back
although nothing is wrong with the version. So does one with so many waiting events that the first new one is not confirmed in time. During the switch nothing is
collected for some seconds, and longer if the new version does not start. A damaged queue ends the switch.
If the disk takes no writes at all, the old version runs, but the journal cannot say so: the dashboard shows "Switching" until there is room again. A kill in the moment between two
steps can end a switch that nothing was wrong with ("interrupted"); it can be asked for again.

**Cost of reversing.** Low: `--no-remote-updates` on each node, then drop `software.py`, the switch part of the installer, the event and the card.

### ADR-0038: Somebody counts at a line once they are clearly on its other side

**Accepted** (2026-12-24), experimental: nothing is counted until somebody defines a line. Item 6 of the roadmap, first part (node, protocol, core, API). Builds on ADR-0010,
ADR-0018 and ADR-0036.

**Context.** Zones say where somebody was, not which way they passed a gate. A count by the lower edge of a box is easily wrong: the edge shakes, legs are hidden, people stand on
the line or turn back on it. And near a masked place a wrong lower edge would tell of somebody who must not be told of.

**Decision.**
1. *A line* has two points and a name, 0 to 4 for a camera. "In" is towards the right hand of whoever goes from the first point to the second in the picture.
2. *The rule* (`lines.py`) looks at the middle of the lower edge, sighting by sighting, in the order in which the tracker takes them. Near the line is neither side: 0.15 of the
   size of the box across the line, at least 0.01 and at most 0.08. The first side takes 3 clear sightings. The other side takes `min_hits` sightings over the time a zone takes (3
   over about 1.8 s), or one clear sighting if the track, a confirmed one, ends there. The last step over the line must go through it and not round an end. The event has the time
   of that step.
3. *Joins and splits* (ADR-0036): what a track has seen of a line belongs to the track. While the tracker is guessing, it holds the sightings back and gives them to the rule
   afterwards, so a passage is told late but once, with the right time. After a fault of the tracker, a stop or a new line the count begins anew: what was under way is lost, not
   told twice. But a restart, and so a switch of version (ADR-0037), can also add a false passage, mostly where legs are hidden or a step ends just over the line, because
   the new tracker does not know how high the person was before. A reviewer stopped the count at 11,402 moments (made-up tracks, 8 pictures a second, "hard"): after 306 stops
   more was counted than without the stop, and in 305 of them more than really happened.
4. *Legs.* Legs that go out of sight, or come into it, move the lower edge over the line though nobody walked. So the box on the new side is compared with the box on the old side:
   from one sighting to the next, and once more, by the mean of the last clear ones on each side, when the new side settles or the track ends. If the height changed by a quarter or
   more, and the height divided by the width did so too in the same direction, and the feet would still be on the old side with the height that goes with the width, nobody passed.
   Somebody who comes nearer to the camera grows both ways and does count. The stride may be the widest part of somebody, so a box without legs can be narrower too. Two sightings
   at most 0.5 s apart are therefore also compared by height alone (a quarter; a third for the ones before them, up to 0.3 s back). If the legs go little by little, the boxes do
   not tell for sure. Then the word waits: until the feet are back on the old side (nobody passed), until the box is as high as before or its shape is as before, or until the track
   ends (somebody passed, told late with the time of the step). This wait begins if the height fell by a quarter and height divided by width is below 0.88 of what it was. A step
   that is taken for legs leaves the real step before it as it was, so a detector that misses the legs in single pictures does not wipe out a passage. A real step back ends it, and
   so do 3 clear sightings in a row on the old side, because the step back may have been taken for legs.
5. *Hidden places: if in doubt, no crossing.* A sighting counts for nothing, and what the track had seen before it is forgotten, if a mask or a protected zone touches the place
   where the feet may be: from a fifth of the height above the lower edge, because a shadow lets the box end too low, down to the end of the picture, as wide as the box. The same
   if the straight step between two sightings touches one. This is asked first. After it, sightings with the feet cut off by the edge of the picture are skipped. A camera that was
   not told which zones are protected counts nothing. No event and no refusal tells of a passage that was left out. The log on the node says once that a line is at such a place,
   without a name.
6. *Events.* Six types, `vision.{person,vehicle,animal}.crossed_{in,out}`, with the name of the line, no metadata, and always the confidence 1: that of the sighting could be the
   very one of "entered" or "exited". So a crossing carries no track number. It is not anonymous for that: where few people pass, its time still links it to a visit. `sensor.lines`
   describes the lines: first how many, before the zones, then each. A camera that can count at lines and has none says 0 (changed with the editor, item 10). A report that was cut
   off even before that looks like one of a node that is too old for lines, as one that was cut off looks like one with fewer zones. Without a line every other event is as before.
   Passages are no arrivals: no existing count takes them.
7. *Settings.* `lines` is a key of the settings command like `zones`: signed, checked as a whole before anything is applied, kept by the node, and reverted in the same way. A
   camera has no zone and line of one name. Consent, Forget, viewers and the changes of the setup treat a line as they treat a zone. The server is not told that a name is masked.
   But the node refuses such a name with `invalid_setting`, so an admin who tries names can guess that one is taken or masked, as with zones. The server refuses to go back to zones
   of which one has the name of a line now.
8. *Coverage* (ADR-0029) is asked for a zone or for a line: two cameras may use one name for both. The passages of one kind, without a name, were watched only while a camera
   reported a line. A deletion or a refusal of passages alone makes no visit "not known" (`crossings_only` in the record of Forget). For viewers a Forget counts as it did before,
   also if it took passages alone: what it took may have been in a zone of that name that they are not shown. A deletion by a wider prefix, such as `vision.person.`, makes the
   visits not known also where it met passages only: it errs on the safe side. If the name of a zone goes to a line of the same camera, a viewer's report still shows the old
   visits, with nothing watched and `no_camera`. The other way round, if a line becomes a zone of the same name, viewers still get the old passages: the name is shown to them now. Viewers are not told when a line was drawn: for the time before it they read 0.
9. *The version of the camera stays 0.0.3*: no count without a line moves.
10. *The editor* (`static/lines.js`) offers a line only for a camera that says how many it has, 0 included (`GET /api/lines/cameras`). It cannot tell "no lines" from "too old" by
    anything else: only a node with `--remote-updates` names its version (ADR-0037), and that is a checksum, which does not say what it can. The version of the camera did not change. For the comparison of two reports a count of 0 is the same as none, so the zones
    stay certain over an update. It is an event of its own because an older core refuses a whole event with a field it does not know: a new field in `node.status` or
    `sensor.adapter` would lose that whole report, and this loses only itself. Only what was changed is sent, so a node that is too old still takes zones.
    The change replaces all lines or zones, so it may only start from what is known. `GET /api/zones/drawn` gives the editor what one camera has, with a stamp for zones and one
    for lines: a hash over the camera, the names and the points to four digits. The editor sends the stamps back (`started_from`, never sent to the node). The server works them out
    again under the write lock and refuses with 409 if they differ. A stamp and not the shapes: with them, 16 zones of 32 corners would no longer fit in a request (16 KB).
    Only what the asker was shown goes into it, so it tells nothing more. It is the same for every account and after a restart.
    *Not known is not none.* There is no stamp, and the editor does not open, while a camera has been silent for two hours, while its report is not certain, and while somebody
    else's change has no answer. A change that was sent is settled by the node's answer, or by a report that the node made after the change ran out. A report from before that, also
    one that comes late out of the node's store, settles nothing: the node may have carried the change out after it. The time is that of the node's clock, by which it judges
    whether a change ran out, and not later than the report came. The same goes for a change that a switch-off took the place of ("Replaced"): it may have been carried out before.
    So may one that core itself closed after it was sent, because the node's key file was gone.
    A change that ran out and was never sent does not count. A camera that reported that it has none gets its first one. A report that names less than the one before counts only
    once the node sent something after it: the rest could be on its way.
    *One's own change without an answer* is what the editor starts from: it shows it and says so. Two windows of one person are therefore told apart too: the second is refused.
    The report of a change comes before the node's answer to it, so a change is waiting or reported, never neither. All this holds for zones as well, which had the same holes.
    A client that sends no stamps is served as before.
    *A switch of the node's version* (ADR-0037) changes none of this. It is no change of zones or lines, so it leaves none waiting, and whichever version runs in the end
    reports what the camera has at its start. A version from before this item says nothing of a camera without lines, so none can be drawn there until it is updated. One from
    before the lines, which only a terminal can go back to, loses them: a draft from before is refused then, and Revert puts back
    what the camera reported, not lines whose command had run out before that report.
    *On the map* "in" and "out" are texts of their own, each with its whole box on its side of its line, off every arrow, line and other text. The map shows one camera at a
    time, because two pictures have no place in common; its choice is that of the editor and the walk test too. They are placed for all lines of the map together: an arrow
    touches no other line, the word nearest to its head is its own "in", and each word is nearer to its own arrow than to any other. An arrow and its "in" come together or not
    at all, and "out" only with them. Lines without an arrow are named below the map, with the direction in words.
    The name of a line gives way to them: it is moved, shortened or left out, and the list has it whole. The boxes are measured in the browser, anew for each width and
    size of the letters.
11. *Figures.* Lines have their own tables on the Overview (today) and in Activity (90 days, and the last 8 weeks), with the watched time beside them; a viewer gets the numbers without it, as with zones.
    In the CSV report they are rows of their own (`area` is `line`), after the zones. The four counts of visits are empty there. The passages stand in six columns after the last of
    before, and only in a file with a line: no row or column that somebody reads today changes its place or its value.
    `provenance` of the summary counts passages apart (`passages`), and `mixed` is true for them too, so that real and simulated ones are not added up unsaid.

**Measured, made-up tracks only.** `scripts/line_cases.py` with the real tracker, 100 runs of each case (10 of those with 10 minutes), in percent, easy / hard. Right: exactly the
right counts. False: a passage was told that did not happen. Easy: boxes shake by 2% and 5% of the sightings are missing; hard: 5% and 15%. This says nothing about a real camera.

| Case | 8 a second: right | false | 5: right | false | 2: right | false |
|---|---|---|---|---|---|---|
| towards 4s | 100 / 99 | 0 | 100 / 100 | 0 | 45 / 34 | 0 |
| two towards and away | 100 / 99 | 0 | 100 / 98 | 0 | 46 / 22 | 0 |
| two side by side | 100 / 99 | 0 | 100 / 94 | 0 | 23 / 6 | 0 |
| sideways 5s | 100 / 100 | 0 | 100 / 100 | 0 | 0 / 0 | 0 |
| sideways 2.5s | 100 / 86 | 0 | 0 / 2 | 0 | 0 / 0 | 0 |
| two sideways opposite 5s | 89 / 74 | 0 | 94 / 81 | 0 | 0 / 0 | 0 |
| car 2.6s | 100 / 99 | 0 | 99 / 94 | 0 | 1 / 2 | 0 |
| car 2.2s | 94 / 85 | 0 | 66 / 37 | 0 | 0 / 0 | 0 |
| car 1.6s | 0 / 0 | 0 | 0 / 0 | 0 | 0 / 0 | 0 |
| turns back on the line | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| turns back a step beyond | 100 / 98 | 0 / 2 | 98 / 96 | 2 / 4 | 100 / 100 | 0 |
| two meet and turn back | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| goes over and back | 100 / 100 | 0 | 100 / 93 | 0 | 0 / 0 | 0 |
| goes a little over for 1s | 94 / 90 | 6 / 10 | 90 / 72 | 10 / 28 | 100 / 100 | 0 |
| stands on it 10 minutes | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| big box stands on it 10 minutes | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| not seen for 3s at the line | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 91 | 0 |
| not seen for 6s at the line | 0 / 0 | 0 | 0 / 0 | 0 | 0 / 0 | 0 |
| seen first 0.15 before | 100 / 94 | 0 | 84 / 67 | 0 | 0 / 0 | 0 |
| seen first 0.05 before | 0 / 0 | 0 | 0 / 0 | 0 | 0 / 0 | 0 |
| appears beyond with hidden legs | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs hidden for 3s before the line | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go and come back in 0.5s | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go and come back in 1s | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go and come back in 3s | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go in 0.1s 50% shorter width x0.8 | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go in 0.1s 50% shorter width x0.65 | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 94 | 0 / 6 |
| legs go in 0.1s 40% shorter width x0.8 | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 95 | 0 / 5 |
| legs go in 0.1s 40% shorter width x0.65 | 99 / 89 | 1 / 11 | 88 / 73 | 12 / 27 | 23 / 33 | 77 / 67 |
| legs go in 1s 50% shorter width x0.8 | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| legs go in 1s 50% shorter width x0.65 | 100 / 91 | 0 / 9 | 100 / 91 | 0 / 9 | 100 / 94 | 0 / 6 |
| legs go in 1s 40% shorter width x0.8 | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 97 | 0 / 3 |
| legs go in 1s 40% shorter width x0.65 | 0 / 3 | 100 / 97 | 0 / 14 | 100 / 86 | 2 / 23 | 98 / 77 |
| walks along behind a parked car | 100 / 100 | 0 | 100 / 99 | 0 / 1 | 99 / 86 | 1 / 14 |
| goes behind a hedge and is lost there | 31 / 48 | 69 / 52 | 52 / 53 | 48 / 47 | 42 / 60 | 58 / 40 |
| comes out from behind a hedge | 17 / 51 | 83 / 49 | 29 / 60 | 71 / 40 | 45 / 70 | 55 / 30 |
| comes nearer and turns width x0.7 | 100 / 86 | 0 | 98 / 68 | 0 | 21 / 20 | 0 |
| comes nearer and turns width x0.6 | 2 / 12 | 0 | 0 / 7 | 0 | 0 / 1 | 0 |
| sits down a step beyond | 0 / 0 | 0 | 0 / 0 | 0 | 0 / 1 | 0 |
| gets up and comes | 100 / 99 | 0 | 100 / 98 | 0 | 64 / 48 | 0 |
| goes away and turns to the front | 100 / 100 | 0 | 100 / 93 | 0 | 87 / 52 | 0 |
| a car turns on the line | 100 / 98 | 0 | 100 / 97 | 0 | 93 / 64 | 0 |
| goes away and comes back | 100 / 93 | 0 | 100 / 95 | 0 | 86 / 52 | 0 |
| comes nearer 4s | 100 / 99 | 0 | 100 / 97 | 0 | 70 / 45 | 0 |
| goes away 4s | 100 / 98 | 0 | 100 / 95 | 0 | 85 / 62 | 0 |
| comes nearer 4s not seen for 1s | 100 / 100 | 0 | 100 / 98 | 0 | 61 / 40 | 0 |
| goes away 4s not seen for 1s | 100 / 95 | 0 | 100 / 99 | 0 | 88 / 63 | 0 |
| comes nearer 4s not seen for 2s | 97 / 84 | 0 | 92 / 91 | 0 | 20 / 12 | 0 |
| goes away 4s not seen for 2s | 0 / 2 | 0 | 0 / 1 | 0 | 0 / 0 | 0 |
| comes nearer 4s legs dropped in 3% | 85 / 88 | 0 | 94 / 88 | 0 | 64 / 37 | 0 |
| goes away 4s legs dropped in 3% | 93 / 90 | 0 | 96 / 94 | 0 | 85 / 43 | 0 |
| comes nearer 4s legs dropped in 10% | 65 / 59 | 0 | 68 / 65 | 0 | 56 / 33 | 0 |
| goes away 4s legs dropped in 10% | 74 / 78 | 0 | 80 / 77 | 0 | 58 / 42 | 0 |
| comes nearer 6s legs dropped in 3% | 91 / 80 | 0 | 90 / 90 | 0 | 84 / 71 | 0 |
| goes away 6s legs dropped in 3% | 91 / 93 | 0 | 92 / 93 | 0 | 83 / 81 | 0 |
| comes nearer 6s legs dropped in 10% | 49 / 50 | 0 | 61 / 62 | 0 | 74 / 60 | 0 |
| goes away 6s legs dropped in 10% | 76 / 81 | 0 | 83 / 85 | 0 | 72 / 73 | 0 |
| goes over and back and then the legs go | 100 / 100 | 0 | 100 / 92 | 0 / 8 | 41 / 39 | 59 / 61 |
| goes over and back unseen legs and then the legs go | 100 / 100 | 0 | 99 / 91 | 1 / 9 | 53 / 42 | 47 / 58 |
| strides along behind a parked car | 62 / 78 | 38 / 22 | 67 / 78 | 33 / 22 | 87 / 82 | 13 / 18 |
| stands with a pushchair behind a hedge | 0 / 3 | 100 / 97 | 0 / 3 | 100 / 97 | 0 / 6 | 100 / 94 |
| turns with hidden legs | 1 / 20 | 99 / 80 | 70 / 61 | 30 / 39 | 100 / 97 | 0 / 3 |
| 2 stand about 0.02 from it 1 minute | 100 / 94 | 0 / 6 | 98 / 94 | 2 / 6 | 98 / 82 | 2 / 18 |
| 4 stand about 0.02 from it 1 minute | 70 / 33 | 30 / 67 | 77 / 43 | 23 / 57 | 66 / 48 | 34 / 52 |
| 2 stand about 0.05 from it 1 minute | 100 / 98 | 0 / 2 | 100 / 94 | 0 / 6 | 99 / 84 | 1 / 16 |
| 4 stand about 0.05 from it 1 minute | 53 / 33 | 47 / 67 | 38 / 20 | 62 / 80 | 25 / 13 | 75 / 87 |
| 2 walk along level 0.02 from it 1 minute | 100 / 89 | 0 / 11 | 97 / 85 | 3 / 15 | 89 / 74 | 11 / 26 |
| 2 walk along upright 0.02 from it 1 minute | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 99 | 0 / 1 |
| 4 walk along level 0.02 from it 1 minute | 82 / 47 | 18 / 53 | 80 / 48 | 20 / 52 | 61 / 52 | 39 / 48 |
| 4 walk along upright 0.02 from it 1 minute | 96 / 96 | 4 / 4 | 99 / 91 | 1 / 9 | 98 / 93 | 2 / 7 |
| 2 walk along level 0.05 from it 1 minute | 99 / 90 | 1 / 10 | 96 / 71 | 4 / 29 | 33 / 24 | 67 / 76 |
| 2 walk along upright 0.05 from it 1 minute | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| 4 walk along level 0.05 from it 1 minute | 67 / 41 | 33 / 59 | 59 / 20 | 41 / 80 | 3 / 0 | 97 / 100 |
| 4 walk along upright 0.05 from it 1 minute | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |
| lost for good a step beyond | 19 / 29 | 81 / 71 | 46 / 66 | 54 / 34 | 97 / 100 | 3 / 0 |
| round the end | 100 / 100 | 0 | 100 / 100 | 0 | 100 / 100 | 0 |

Many wrong runs are passages that were missed. In "two sideways opposite" two who cover each other are mostly taken for one another, so both are missed. False ones come from people
who stay near the line and hide each other, from who is a second or more beyond it and comes back, from who is lost a step beyond it, and from legs.

*The rule about legs has two errors.*
- *A false passage* when legs go out of sight or come back. While the width stays: 0 of 100. If the box gets narrower too, at 5 and 8 a second: 0 to 2 of 100 where 40 to 50% of the
  height goes at once with a fifth of the width, and little by little 0 to 9 of 100 in three of four cases. In the fourth, 40% of the height and 35% of the width, the box keeps
  nearly its shape, like that of somebody who goes away: 86 to 100 of 100, and 1 to 31 if it is at once. Somebody who walks along behind a parked car: 0 to 1 if the width of the
  box is steady, but 21 to 38 if the stride changes it, and 30 to 45 with a reviewer's walker. Somebody who is lost behind a hedge, or comes out from behind one: 38 to 83. Somebody
  with a pushchair behind a hedge: 96 to 100, because the pushchair goes out of sight with the legs and the shape stays. Somebody who stands there with hidden legs and turns, so
  that the width goes up and down by 30%: 25 to 100, and 8 to 53 in a reviewer's scenes, because the wait ends when the shape is as before.
- *A real passage that is dropped* because it looks like legs. People who come nearer or go away in one shape and are seen all the time: 0 to 6 of 100 at 5 and 8 a second, and
  those are not all due to this rule. But if the shape changes at the line it costs more: who comes nearer and turns from the side to the front, with a width of 0.7 of before, is
  missed in 0 to 35 of 100 (20 to 64 in a reviewer's scenes), with 0.6 in 82 to 100. Who sits down a step beyond the line is always missed. If the detector misses the legs in 3% of
  the pictures, at 5 and 8 a second, 3 to 24 of 100 passages are lost, and in 10% of them 15 to 55: a box without legs also spoils the mean that the next ones are compared with.

*These numbers flatter the rule a little.* Its limits (a third at once, 0.88 for the shape, the 0.5 and 0.3 s) were chosen by trying several on the runs of this table. The ranges
above are therefore over these runs and 100 others with other random numbers, made after the choice. The others were like the table, or a few of 100 worse. But they are the same
invented scenes: a scene of another kind can do worse.

We accept the dropped ones: one that is missed is one less, but a false one comes again each time that somebody stands behind a parked car. Two other ways were measured. Taking
every box that may have lost its legs for legs, without a wait, loses everybody who goes away and turns to the front, and still tells 22 to 99 of 100 false ones, as the legs come
back. Waiting for every box that got a quarter less high, whatever its shape, stops the false ones of the fourth case and behind the parked car (0 of 100), but then who goes away
over the line and comes back is never counted.

**Beside a protected zone.** 60 scenes for each of 24 cases (the zone above, beside or below the line; 1 to 3 people whose real feet never leave the zone; boxes that shake by 1 to
8%, show only the upper body or head, take in a shadow or a reflection, or show one side of the body): **0** crossings told. If only a foot in the zone itself is left out: 33,
nearly all with the zone below the line and only the upper body (11) or head (21) found. With zones and lines at random places, 400 scenes for each of the eight kinds: a false
crossing in 0 scenes of seven kinds, and in **8 of 400 with a reflection** of 150 to 200% (5 in 400 more). But 0 of 400 is not never: with one zone (x 0.37 to 0.82, y 0.34 to 0.62)
and one line, from (0.5, 0.65) to (0.22, 0.39), a box that shows only one side of the body gave one in 2 of 300 scenes; a reviewer found this place. Looking up only a tenth of the
height gives 8 with a reflection and 2 with a shadow of 120%; 0.35 gives 1 with a reflection, a half none. None of them helps where only one side of the body is seen.

The price, right counts of people who pass in the open on a way that begins or ends just outside the zone, in percent, in brackets without a protected zone:

| The zone is | line 0.05 away | 0.1 | 0.15 | 0.2 |
|---|---|---|---|---|
| above the line | 0 (0) | 0 (98) | 52 (100) | 53 (100) |
| beside it | 0 (90) | 50 (100) | 53 (100) | 53 (100) |
| below it | 0 (0) | 0 (100) | 0 (100) | 0 (100) |

Looking up a fifth instead of a tenth costs the 27% that a line 0.1 below a zone had, and nothing else here. 0.35 would cost the line at 0.15 too, and a half also that at 0.2. Who
walks towards the zone is missed more often than who comes from it: what was seen is forgotten before the 1.8 s are over.

**Rejected.** *Leave out only a foot that is in the zone:* see above. *Tell of a passage at the step over the line:* who sways on it counts again and again. *A `track_id` in the
event:* it would tie the passage to a visit, and nothing needs it. *In minus out as "inside":* every miss stays in that sum. *A version number of the
node, to tell which can count at lines* (that of ADR-0037 is a checksum, and most nodes do not send it)*:* more than the question needs, and a motion camera of a new node cannot either. (A report of no lines from every camera was rejected here at
first, because an older core refuses it. It is what the editor goes by now: one refused event an hour, and no figure changes, tried with the core of before ADR-0038.)

**Limits.** Made-up boxes are not a detector. Who is first seen just before the line, is out of sight for longer than the tracker waits, or passes in under about 2 s is missed. At
2 pictures a second nearly everybody is. If the feet are out of sight all the time, the count goes by what is seen of the body.
- *Beside a hidden place* a reflection, a shadow longer than a fifth of the box, or a box that shows one side of somebody at the edge can still make a crossing of somebody who
  never left it (numbers above).
- *People who stand about* on both sides of a line and hide each other are told as passages: with four people within 0.02 to 0.11 of it for a minute in 23 to 80 of 100 runs at 5
  and 8 a second, with two in 0 to 6. If they walk to and fro along the line it is 0 to 29 with two and 18 to 80 with four. At an upright line it is 0 with two and 0 to 9 with
  four, because the feet do not come so near to it when one hides the other's legs.
- *Legs out of sight for part of the way* (a parked car, a hedge, a counter) give false passages. The line has to be where the feet are visible.
- *A detector that misses the legs now and then* loses passages: at 5 and 8 pictures a second up to a quarter if that is in 3% of the pictures, up to 55% if it is in 10%, and more
  at 2 a second (numbers above).
- *A passage that waits* is told when the track ends, perhaps long after it happened, and an alert is as late. It can wait as long as the person stays, and a stop, a fault or new
  lines lose it.
- *A change of the shape at the line* (turning to the front, sitting down) can lose a passage.
- *Who was last seen a step beyond* the line counts, also if they turned back unseen: 34 to 81 of 100. A longer wait there would lose everybody who leaves the picture quickly.
- *What is under way is lost* at a stop, a fault or a change of the lines.
- *A video file* with `hit_period_s` 0 goes by pictures and not by seconds: somebody who sways 0.035 to each side of a line once a second gives 79 events in 40 s. A camera, which
  goes by seconds, gave none for sways of 2, 4 and 8 s.

**Reviewed** by two other Claude agents, whose findings are worked in. Codex declined to review with its security notice.

**Cost of reversing.** Low: take the lines away. Stored crossings expire with the other events.

### ADR-0039: A Pi without internet is installed from a folder that vouches for damage, not for its maker

**Accepted for building** (2026-12-25; the owner has not yet answered the questions marked below), experimental.

**Context.** Installing a node downloads its Python packages, and for a camera the detector model. On a closed network there was only `--wheels`: a directory that somebody collected
by hand, with whatever versions it had, without a hash check and without the camera packages. There is no signing key, and nobody has decided who would hold one (ADR-0013).

**Decision.**
1. *One folder*, made by `scripts/offline_bundle.py make --nodes-only` from a committed version: the packages, the model with its licence, `bundle.json`, `START.txt` and `SHA256SUMS`.
   Plain files without links, readable by `sha256sum -c`. It says nothing about who made it or where.
2. *The source decides what is right.* Packages and model must have the hashes that the source folder on the server names. The bundle's own list finds damage; it does not decide
   what may be installed. pip asks for the same hashes again on the Pi.
3. *Checked before the first change*, every fault named: the list, the hashes, the format, the parts, the version of the folder, then the Pi's Python, processor and room. No option skips
   it and nothing falls back to the internet. Names are held against fixed patterns, and no text of the bundle is used as a path or a command.
4. *The same version, however it came.* The name of a release and its record do not depend on where the packages came from.
5. `--wheels` asks for the same hashes (**owner to confirm**: directories collected by the old guide are refused).
6. The camera packages are in it unless `--no-camera` is given (**owner to confirm**): nobody should find out on site that they are missing.
7. The version of the bundle has to be that of the folder, though packages of a neighbouring version would often be the same: one rule, which also holds once the server's images are in it.
8. *A package is what it was built for, not what it is called.* pip chooses by the file name, and the list has one pool of hashes for all files of a package: two with exchanged names
   pass both. So the `Tag:` lines inside have to be those of the name, and fit the Pi's Python, processor and C library, on the server and again on the Pi.
9. *pip on the Pi reaches nothing.* `--no-index` alone leaves `find-links` of a `pip.conf` or a variable: no such setting and no proxy is passed on. It gets exactly the files
   that were looked at and never the folder, where it could take another by its name. Online and in `make` they count, because
   a site may need its own index; the hashes hold there too.
10. *Each install is received in a directory of its own* below the node's (`/tmp` is often kept in memory), locked while something of it runs. So a computer that falls silent blocks nobody,
    and what is left over is known. It counts as free space, and is cleared by a short command of its own before anything is received, so that the space is there. Of what a cut left, only a directory with the
    name and the mark that this program gives, of this account and no link, is deleted (a version that an older installer began has no mark, and goes only if it is the very one that is being installed). The lock of the installation is held by every program that it starts, so a pip that outlives it is not disturbed. The installation itself is one at a time.
11. *A version is kept only if its packages load.* One that was made in this run and does not start goes; one that never ran and does not work is made again.

**What a bundle without a signature proves**

| Claim | True? | Because |
|---|---|---|
| No file was damaged on the way | yes | `SHA256SUMS` |
| Nobody changed it on the way | **only** if the fingerprint was compared, and came by another way than the bundle | who changes a file can write a new list |
| The packages and the model are the ones that the source names | yes, as far as the source folder on the server is trusted | their hashes are in the source |
| It was made from the version that it names | **no** | that is a text that anyone can write. It has to fit the folder, no more |
| It comes from the SignalWeave project, or from the person you think | **no** | that needs a signature |

The fingerprint is the first 20 characters of the SHA-256 of `SHA256SUMS`: 80 bits, too many for somebody to make a second bundle with the same ones, few enough to read out by phone. The
words follow from this: `check` says "Every file is as it was when the bundle was made. This does not say who made it", and never "verified" or "authentic".

**Rejected.** *A single archive:* a damaged part has no name, and it needs the space twice. *A question "does it match? y/n":* people press y. *A key made for this only:* a signature that
nobody can check against a known key says less than it seems to. *Trying the internet when a part is missing:* on a closed network that is the one thing that must not happen.

**Limits.** Hardware-dependent. What was measured on a Pi is in research/HARDWARE-BENCHMARKS.md. `python3-venv` has to be on the Pi. Packages are
sent in full with every install, also if the version is there already. Between the check and the use somebody with access to the folder can change it: a changed package is refused on the Pi, and
of the detector model exactly the bytes are sent whose hash was looked at. Server and broker images, updates and restores are not covered yet.

**Cost of reversing.** Low: the online install is unchanged. Whoever has bundles needs a new one if the format changes; an unknown format is refused by name.

### ADR-0040: A server is installed and updated from a bundle by image id, and afterwards downloads nothing unasked

**Accepted for building** (2026-12-25; the owner has not yet confirmed the answers marked below), experimental. Extends ADR-0039.

**Context.** ADR-0039 covers the Pis. A server still built its image from the internet and pulled the broker by the digest of its index. That digest does not survive the trip: after
`podman save` and `podman load` the pinned reference is not found, but the image id (the SHA-256 of the image's configuration, which names the digest of every layer) is the same.
Tried with podman 5.7.0 in empty stores; a layer swapped under an unchanged configuration is refused by podman, and a load that is killed or gets a cut archive leaves no image.

**Decision.**
1. *The same folder*, with `source.bundle` (git, with the history), `server-amd64.tar.gz` and `broker-amd64.tar.gz`. All three or none.
2. *The image id says what an image is.* `infrastructure/docker/broker-images.txt` has the broker's id beside the pinned digest, and CI asks for it. The server image has the id in
   `bundle.json` and says itself that it is of the bundle's version. `make` builds it anew from the files of the commit as git keeps them (`export`), not from the working tree, so that nothing that is
   hidden, ignored or changed there gets into it, and neither attributes nor filters of git count. It is not `git archive`, which obeys those. An image that has the name of this version already is not
   used, because it can come from a working tree, and not replaced: the new one stays without a name on the maker's computer. It is built without podman's
   cache, which does not see with which options an earlier build ran a step (seen: files of a folder given with `-v`). That is what `make` does, not what a receiver can check: for whoever gets the bundle, that the image comes from that source is the word of its maker.
3. *Archives without names.* A load with a name takes that name away from an image of the machine. So the images are saved without one, and each image gets its name only after its id was compared. podman
   never gets an archive of the bundle: it reads some of them in another way than Python does (four ways seen with podman 5.7.0, each of which moved a name), and a check of the file could only close
   the ways that are known. `copy_image` takes out what counts, the configuration (its hash is the id) and the layers (their hashes are in it), and writes a new archive with only these, plain headers
   and no name, straight into `podman load`. So what is loaded is what was hashed, also if the file is swapped after the check. What else is in the file has no effect and is not looked at. A name that another image has is refused, never moved; so is one of which podman does not say whether it is free.
4. *Three lines in the settings file:* `SW_IMAGE`, `SW_BROKER_IMAGE` and `SW_PULL=never`, written at once and before the first start. Without them the compose file means what it
   meant before. The services with a `build` section have no `pull_policy`, because there each value changes what Docker does; our scripts ask for the image first instead, and its
   name begins with `localhost/`, for which podman asks no registry on the network.
5. *Compose stops what runs before it finds that an image is missing.* So every command that starts the server asks for both images first and refuses while nothing is changed. The broker has
   to have the id that the source pins, the server image the version or the begin of the id that its name says (`startable`: one function for init, upgrade, rollback and restore, also with
   `--online`). An engine that gives no clear answer, or one that cannot be read, stops the command. Only the way back after an upgrade that failed does not ask again, because a server that is down is worse: its image was
   looked at before the switch, and the id of what runs is compared afterwards. That holds for servers without a bundle too: only a clear "not there" leads to a build, and compose gets `--no-build`.
   Otherwise those servers are told of a name that does not fit, as before, and not refused; only an image given with `--image` has to fit its name everywhere.
6. *`signalweave_init.py --bundle` only installs.* A project with containers or data, or a settings file that names another image, is refused, and the message names the upgrade. The same bundle again is not: that completes a cut and brings
   back a lost image. A server that was upgraded since gets only the broker's image back. Its own comes back as itself, from a copy or built from its commit (`offline_bundle.py image`): no
   message leads to another version, because an older server must not get newer data.
7. *`--online` is the only way back.* It fetches the broker first and only then takes the two lines out, so that a failed download leaves the server as it was.
8. *An upgrade from a bundle changes both images, and going back puts both back.* `server_upkeep.py upgrade --bundle` checks as an install does, loads, and then takes the way of every upgrade. The three lines are
   written at once, so no cut leaves the settings with one image of each version. The new broker has to be healthy too. A failed upgrade, and a `rollback` to a backup whose settings name a bundle's broker, start the
   server with the broker of before. The image of that one is looked for before anything is stopped, and its name has the begin of its id. If it is gone, an upgrade stops there, and a `rollback` keeps the newer broker and says so. It is not asked whether this folder pins it, because
   the folder is the newer one already. A server that was installed with internet has no such name for its broker, and the reference in the
   newer folder can mean another image. So the upgrade gives the image that runs the name `localhost/signalweave-broker:<begin of its id>` before the switch, and `backup.json` has the whole id (`broker`, which
   older programs ignore). Going back starts the server with that name and without a download, but writes the settings as they were, without the lines that were not there. What a later start by the setup
   command would take instead is said, with the `git checkout` that makes the folder fit again; a line that this program prints to start such a server names the broker, and
   the setup command refuses if the broker of the folder is not on the machine. It knows that another one ran from the broker's container: after `podman-compose down` there is none, and only the hint after the failed start is left. An upgrade without a bundle looks for that broker too, and downloads it before anything is stopped. If it cannot be had, a `rollback` takes the recorded one, by its id.
9. *Never an older server on newer data.* The commit of the version that runs, or that made the backup, has to be in the history of the folder, which is that of the bundle, and the schema of the bundle's
   image must not be lower. The schema alone does not say enough: not every change of the data has one. A version without a commit is refused for an upgrade; a backup that names none is compared by schema only, and that is said.
   On a server from a bundle `upgrade` refuses an older version, or one of another line of the source, also with `--image` or from a folder that was put back; only `rollback` goes back. If git does not know
   one of the two versions, the schema is compared.
   For a restore this comes before secrets or a volume are made; `backup.json` has `version` for it, a key that older programs ignore, so the format stays 1.
10. *The person moves the folder, not the command:* `git fetch` from `source.bundle` and `git merge --ff-only`. A command that replaced its own source would go on with the old program in memory and the new files on the disk, and an old
   program would judge a new bundle. This way the program that checks is of the bundle's version, as at an install, git says by itself what stands against it and changes nothing then, and a failed upgrade has not touched the folder.

**Owner to confirm** (the recommended answers were taken): git, openssl, podman and podman-compose are a condition, and the server is amd64 only; the guide offers bundles before there is a
signature, with the words of ADR-0039; none is published before it is signed; downloads are refused until `--online`; the camera packages are always in; the time source of a closed site
is documented and not built. Open as before: who holds a signing key.

**Rejected.** *A registry on the server:* one more service, for one install. *An OCI archive that keeps the digest:* podman's own store does not keep the digest of the index, which
the pin names. *Going online by itself when an image is missing:* that is the silent fallback that this is against.

**Limits.** amd64 and podman only; no arm64 broker id is recorded. Updates and restores were tried with real images on one amd64 computer with rootless podman and made-up events (2026-12-26; mosquitto 2.1.2 and 2.1.4): a version and a broker that fail, a cut
while the new broker starts, `rollback`, a restore into an empty podman; no event was lost. The older broker gets the queue that the newer one wrote: 2.1.2 read that of 2.1.4, other versions were not checked. `tests/offline_smoke.sh` repeats install, a failed version, update, `rollback` and restore, with both brokers, in a network namespace that leads nowhere, and accounts for each packet that tries to leave (2026-12-26, that computer: none but the DNS question of T32); a real closed network was not tried. Going back does not move the folder, so the older broker also runs with the newer folder's `mosquitto.secure.conf` and health check. If it does not start, the way back ends with status 3; the nodes keep what core has not confirmed. For a first install the source that checks the bundle comes out of the bundle, so everything
hangs on the fingerprint. `source.bundle` is
the history of the source, with the names and addresses of those who committed: what ADR-0039 says, that a bundle tells nothing about who made it, holds for the rest of it. `podman-compose up` by hand without `--no-build` would still build a missing server image, and a checkout from before this decision does not know the two
settings. podman keeps the archive and a copy of its layers in `/var/tmp` while it loads, and can leave them there if it is killed. Ctrl-C ends it in the same way. Two in a row while an image is built can leave the folder with the exported source in the temporary folder.

The broker's image declares two folders as VOLUME that nothing here uses. They are a tmpfs in the compose files since 2026-12-26; before, each new container of the broker left two empty volumes behind (12 after an install,
a failed update, two updates and a way back), and podman's 2048 locks can run out by that. Nothing cleans up by itself: which volumes without a name belong to this server cannot be told afterwards. With Docker this was not tried: its
documentation says that a tmpfs hides what the image has in that folder, and nothing about a VOLUME.

**Cost of reversing.** Low for servers with internet: the compose file has two variables more. A server from a bundle goes back with `--online`.

### ADR-0041: An account can be limited to places, and every route is shut to it unless it is opened

**Accepted** (2026-12-25), built, experimental (tokens by place: ADR-0033 point 9): `signalweave_api/places.py`, `Places` in core's `service.py`, `static/accounts.js`. Open are Overview, Activity (with the report), History and the saved alerts, read-only.

**Context.** Every viewer sees every zone that is not masked. A guest or a helper should see the gate and nothing else, "on every route and in every export".
The filter for viewers is not enough for that: it lets pass what names no zone (radio, GPS, weather, health), and the coverage names every camera. Tried with two installs that differ only in
what was not given, 16 of 18 viewer requests gave different answers with only that filter narrowed.

**Decision.**
1. *A place is a zone or a line, by its node, sensor and name.* The account sees the places it was given that viewers may see now (`AlertRules.zones_shown`), so never more than a viewer. A new or
   renamed zone is not given. One that is masked or gone is not shown, and is again when viewers are shown it.
2. *Only viewers can be limited.* To the code they stay viewers, with `places` beside the role: many rules ask `role != "viewer"` for "no limit", so a new role would have opened them.
3. *A route is shut unless it is opened*, as for tokens (ADR-0033). `require` refuses a limited account; `limited=True` opens a route, which then answers with `allowed` or only about the account.
   The session, the role and the places are one statement (`AuthStore.who`). With two, a request that ran while the account was deleted answered as for an ordinary viewer. The token says whether a session is limited, so no missing row can lift the limit.
4. *A type of its own.* `allowed` returns `Places` for such an account, not the bare list of zones. Then only `vision.` and `contact.` events of these places count, and what names no zone does not.
   The coverage starts with only the sensors of these places, and of each only what it sends: a deletion of weather data is no gap of a camera, and is not told.
   What it sends goes by all that is stored in these places, and by the zones that it reports. When all of that is gone, the place is not shown any more and the list is "not certain": rather too much is told than too little. Two cases are not told: a camera's
   own zone in which it also reported a contact, and the place of a contact in which it also saw something, with all of that second kind deleted. Only a plugin sends both. To tell it, every sensor would have to show that the other kind was deleted anywhere.
   A sensor that never said what it is makes the list "not certain". It is judged by its reports and by what it sent in these places, and not by core's list, which goes by everything it sent. If an admin marked such a one as removed, that does not count here.
   For an ordinary viewer too, its kind no longer goes by events in zones that viewers are not shown: a list that was complete can then be "not certain". Operators see no difference. A cache cannot take it for a viewer's answer with the same zones.
5. *What cannot be shown is said.* If a place that was given is not shown now, the list is "not certain", not complete. The page says how many were given and how many cannot be shown.
   A count over it has the reason `place_not_shown` for all of the period, and nobody counts as watching (`some_s` is 0), whatever the other cameras did. A count of 0 is then `null`, or an empty cell in the report. No day or hour is judged or learned from, and the progress card gives no date.
   Visits are at zones only, so a line or a door that cannot be shown leaves the count of them alone, and only the list and its own figure are not certain. That needs a record that it was a line at that time, or a sensor that is certainly no camera; else it counts as a zone.
   For these accounts a 0 is `null` too for a time in which nobody is known to have watched; others get the 0 and the coverage beside it, as before. For *vehicles present* that time is now. `provenance` says what the answer is made of, so it keeps its 0.
6. *An older version must not let the account in.* It would ignore the new tables and show everything. So the stored password hash is inverted, byte for byte, and the session is stored under another key: the
   older version answers 401 and leaves everything as it is. **The seal is against an older program's ignorance, and not against a person who has the file**, who can invert it back. It is
   reversible so that ending the limit gives the account back with the same password.
7. *A mismatch shuts.* A session counts only if it is of the kind that the account is. A password that an older version set does not fit until an admin sets a new one, or ends the limit.
   Places without the row that says "limited" (a damaged file) limit too, and shut the account until it has a new password.
   If that row is lost and the account had no places, nothing shows the damage: nobody can sign in, but `add NAME` then makes an ordinary viewer.
   What an admin changes is one transaction, and it ends the sessions of the account. The command, the account list and the audit log (`auth.shut`) name an account that is shut.
8. *Only what viewers are shown now can be given*, so that a typing mistake does not wait for a zone of that name. Changes to accounts and places made with the command are in the audit log.
   The command and the routes of the dialog both go through `Limits`, which has this rule and says what is recorded. A route differs in three things: it asks for the password and code, it writes the record inside
   the change (no record, no change; the command must work when the events database does not), and it sends `seen`, a digest of the account as the page got it: role, password, limit and places. If that is not what is there, within the same transaction, the answer is 409 and nothing is written. That the session is still one of an admin is looked at again in that transaction: signed out everywhere, demoted or deleted while the password was checked, the answer is 401.
   *The reverse does not hold.* The record is in another database and is saved first. If saving the accounts file fails after that (full disk, a crash just then), the log has a change that did not happen. The answer is then an error, or none. The account list says what is so.
   Everything is checked once before the password is asked, because a code is good once.
   The only account that these routes can make is a viewer that is limited from its first moment, and only under a name that is free. (Other accounts, new passwords and roles: ADR-0042.)
   **That is still a new power.** Made limited and then *unlimited*, it is an ordinary viewer. Whoever has an admin's session, password and code can so make an account that goes on after that admin has a new password: before, that took the server. It sees what viewers see and changes nothing.
   What helps: the audit log has `account.added` and `account.unlimited` with who and from where, the account list shows it, and deleting it ends it. After an admin's password was stolen, look at the list for names that nobody knows.
   The route takes the limit away from viewers only. An older version can have given a shut account another role, and ending its limit would let an admin in: that takes the server (`add NAME --role viewer`, or `places NAME --unlimited`).
   Which name is drawn again is found in the page, against a list that it asks for when it opens the editor and again when it sends. The server does not refuse such a change, so another program that sends one is not warned. Only admins can send one, so operators are told nothing.

9. *What is open*, each with `allowed` before anything is counted, never a filter over a finished answer: `/api/events`, `/api/history`, `/history/choices`, `/api/summary`, `/api/digest`, `/api/progress`,
   `/api/first-run`, `/api/report`, `/api/me`, `/api/range`, `/api/alerts`, `/api/alerts/history` and the account's own sign-in. Everything else is refused: sensors and their timeline, the list of problems, changing or sending alerts, radio, `/api/privacy`, the list and making of tokens, and all that operators and admins have.
   - Totals are of the places. In the report the row `site` is that total, and `figures` says `places`. The page calls it "all your places".
   - Visits are missed only by a camera of which the account has a zone. One of which it has only a line counts for that line alone.
     This goes by time: while all that was given of a camera were lines, it can miss no visit and is not in the total, and while nothing given was a zone, the total is not known and never 0. So the total says at any time what follows from the zones alone, whatever period is asked for. In an hour of the digest of which only a part is known to be watched, the number stays and is marked `incomplete`, also when it is 0; it is left out only if nothing of the hour is known to be watched.
     What a name was is told by the descriptions of its camera, and by a visit that was seen there. The figures of the zone and of the line of that name are each "not certain" while it was the other. Between two descriptions that differ, both are: for the hour before the second, or for as long as the camera was not heard before that. Then the total is not certain either.
     While its camera did not name it, it counts as what it was before, so that the account does not learn when it was masked. A change is therefore told as of the next description that names it.
     If it was masked for all of the time in which it was a line (or a zone), no description says that it ever was one, and the answers are as if it had not been. They then differ from those without the mask, but do not say why.
     Of a sensor that never said what it is, its own reports of the place tell what it was. The first of them speaks for the time before, back to where such reports are kept from (that goes by the settings, and not by the place, so a mask at the start does not show). For the time before that, if the sensor was heard then, it is "not certain". If the name changed from one to the other while it was masked, and only reports older than that reach still tell of the first, then the answers for the masked time change when the clean-up takes these reports: before it nobody is known to have watched there, after it the later kind speaks for that time.
   - An account of whose places none is a zone now is told that no visits are counted for it, in the digest and the progress card, and not since when or until when to wait.
   - *Vehicles present* and *sensors reporting* go by the health reports of the cameras and contacts of the places as well: a camera that failed or started anew says nothing of who is still there. No other health report is read, and none is shown.
   - Whether a vehicle detector is missing goes by the cameras of the zones among the places. If one that may be a zone is not shown now, it is not known.
   - Nothing of the weather: no wet or dry days, no comparison, and a simulated weather station does not make the data "mixed".
   - `first-run` names no next step. Its state is `unknown` if a place is not shown and nothing simulated is known.

10. *Saved alerts* (experimental), read only. Rules stay operator-made and for the whole site.
    - Listed are only rules about `vision.` and `contact.` events: anywhere, or naming a place that is shown, as what it is now (a camera's line for a crossing, a camera's zone for another `vision.` rule, a contact for a `contact.` rule). Else a rule about another sensor would show by a name that one of the places has as something else. No rule about system problems (no list of problems, row 5) and none about enrolled devices.
    - Only events of the places match. A viewer's zones let pass what names no zone; `Places` do not.
    - The word for the cameras and the coverage of the history are those of these places. With a place that the rule is about and that cannot be shown, or with no camera among them, nobody is said to watch.
    - Quiet hours are told, since the page needs them to hold banners back. Ids of rules are drawn at random, so a gap in them says nothing.
    - What the account learns of the site's rules: the kind, hours, days, source and cooldown of those "anywhere", that there are quiet hours, and that a rule names a name of its places.
    - Alerts that are sent (ADR-0028, ADR-0044) know no accounts.

**Owner to confirm**

| # | Question | Built as |
|---|---|---|
| 1 | Viewers only, or operators too? | viewers only: an operator sees the map, the picture and who is at home |
| 2 | Is a new zone hidden until it is given? | yes, always |
| 3 | A zone redrawn, or used for another place, under the same name | is still shown, its old events too. The editor names the accounts first |
| 4 | Limited people cannot sign in while an older version runs | yes; otherwise they would see everything |
| 5 | No weather, radio or list of problems for them | yes: they are about the site, not about a place |
| 6 | Start with the History only | done: Overview, Activity and the report followed |
| 7 | Alerts and API tokens by place | the alerts in the dashboard are built, read only, and tokens (ADR-0033 point 9); sent alerts when somebody asks |
| 8 | "Site" | one server is one site. Two groups that must not know of each other get two servers |

**Rejected.** *A new role word in `users`:* the older snapshot tool refuses such a file, so a rollback would put the older accounts back, without the limit. *Hiding in the page only. Rights to a whole
camera or node, or a list of what is hidden:* the next zone would show by itself. *Tying the right to the shape:* every small correction would empty the account. *A filter over the finished answer:* it cannot mend a total.

**Limits.** Places next to each other tell of each other: who enters the yard came through the gate. A deletion for the whole site shows as a gap in the coverage, and so does a restore after
which `restore.carried` says that deletions or refusals were lost: the record does not say of what. In the lab profile alone, `reference()` follows the newest arrival of any sensor if that is over an hour ahead, so there the end of the time told can
come from a hidden one. A hidden line of a shared camera can show: if the camera announces more lines than core has stored,
its description is skipped, and a question about crossings answers "not certain" for the whole period. It says that something is missing, not what. How long an answer takes is not hidden. The list of cameras holds 500 for all: an account whose
camera found no room on it sees "not certain", and so that there are many. What else a sensor sends can decide which one takes the last place on it. A description of a camera that then falls silent counts an hour after it came, because no other sensor may complete it. **The price, for every account:** such a change shows
up to an hour late, and if the connection drops in the middle of a description for over an hour, the log gets two changes that never were (a zone gone, and back). The figure of that zone is then "not known" for the time between the descriptions around it, although the camera watched: 7,200 and 7,872 s in two
trials with a connection that came back after 90 minutes. Operators see that, viewers no difference. That errs on the safe side. Home Assistant, alerts that are sent and
`/metrics` know no accounts. A backup from before the limit brings full access back, as with any older role.

**Cost of reversing.** Low while few accounts are limited: `places NAME --unlimited` for each gives it back as it was. The tables may stay.

### ADR-0042: Accounts and passwords are managed in the dashboard, and a password that an admin gave is good for one sign-in

**Accepted** (2026-12-26, by the owner: "an admin confirms with their password; each change is logged"), built, experimental: `signalweave_api/accounts.py`, `names.py`, `static/people.js`, `static/audit.js`.
It takes the place of the sentences in ADR-0041 (8) that a route makes only limited viewers, no new password and no other role.

**Context.** Another account, a new password or another role took a shell on the server, and nobody could change their own password.

**Decision.**
1. *Everybody changes their own password* with the present one, and a code if there is a second step. The other sessions end, and the page that asks gets a new one: a cookie that somebody copied before ends as well. The old one is looked at again in the
   transaction that writes: of two new passwords at the same time one holds. A request that was under way with the old cookie is refused, did nothing, and is sent once more by the page.
2. *An admin makes an account, gives a new password, changes a role, signs an account out and deletes it.* Each asks for the admin's password and code (`confirm_person`), is tried before the code is used up, and is recorded inside the change:
   no record, no change. The path is that of ADR-0041 (8), with the same limit: the record is saved first, in another database, so a crash just then can leave a record of a change that did not happen.
3. *A password that an admin gave signs nobody in.* The sign-in answers `need: password`, and the page asks for another one, twice. Password, new password and code are sent together, as in ADR-0034 (4), and saved in one transaction with the session. So there is
   no half session, and a wrong code changes nothing. The records of the choice and of the sign-in are written together, last, once the session was found to count: a choice that is taken back is not in the log. Until then no session of the account counts, by the one check of `AuthStore.who`. The given password itself is refused as the new one.
   The mark is the salt of the given password in a table of its own. It holds for that password only: whoever sets another, also an older version, leaves a mark that says nothing. It cannot lock anybody out.
4. *An admin who can sign in is always left.* Nobody does any of it to the own account, and that the one who asks is an admin is looked at inside the transaction. So the one who asks is left. Of two admins who do it to each other at the same moment, the second gets 401.
   The command has nobody who asks, so there the last admin who can sign in is counted (a name of more than 64 characters cannot): it is neither deleted nor given another role. Before, the command did that. `add NAME --role admin` makes another one first, and works without any admin.
5. *Places are neither lost nor widened.* A new password keeps the limit. A limited account gets no other role before the limit is taken away. If an older version made it an operator or admin, nobody can sign in; the page makes it a viewer again and then gives it a password, and it has its limit
   all the time. A deleted account leaves nothing, and one made again under its name is a new one that has what the admin chose.
6. *The page sends what it saw* (`seen`, as in ADR-0041) for a new password, a role and a deletion: 409 if the account is not that any more. That also makes a second try after a lost answer harmless. Signing out does not need it: it does no harm.
7. *Tokens end with the password, the role or the account of their maker*, as before. A role is now changed without a new password, so the change also makes the tokens of the account unfit: else they would work again once it is admin again.
8. *A new name has Latin letters, digits and a few signs*, and may not look like one that is there: case, accents, gaps, `0` and `O`, `1`, `l` and `I` do not tell two names apart. Admins choose a person from a list of names, and a look-alike is how the wrong one gets a role.
   Accounts that are there keep their names. The command refuses the same signs, but only warns of a look-alike: it is for the day on which nothing else works.
9. *The rules are in one place* (`Accounts`, `new_name`, `password_trouble`) for the page and the command. A password has 12 to 256 characters: the sign-in cut off a longer one, so the command could set one that never fitted. `add NAME --given` asks for another at the next sign-in; without it
   the password counts as the person's own, because whoever types it on the server is often that person, and the first admin is made that way.
10. *One new table only*, as in ADR-0033. An older version does not know it and takes a given password as any other. After the next upgrade the person is asked then. Copies have the table.

11. *The log can be read back.* `GET /api/audit` takes `before` for older records and `about=changes` for changes of accounts alone, or `about=accounts` for those and the sign-ins, filtered in the database. Nothing is pushed out, but a list can be made long on purpose:
    right sign-ins have no limit, so *accounts* can be filled by anybody with an account, and slowly by anybody. *changes* takes an account and a password for each record.
12. *After a stolen admin password one command ends everything that was known* (`users only-admin NAME`, only on the server; DEPLOYMENT.md). In one transaction NAME is an admin that sees everything, with a new password and no second step, and no rule asks for one; every other account gets a password that nobody knows and waits
    for an admin to give it one, with its role, places and second step as they were; all sessions, begun second steps and tokens end. A guide of single steps did not hold: with two accounts a script makes again whichever was deleted. A request that was looked at before writes nothing after it, because every change of an account
    looks at the session, or at the password, again in the transaction that writes (tested for thirteen of them). The record is written right after the transaction, because this has to work without the events database, and the command says if there is none. It takes back nothing that was changed elsewhere.
13. *No new name has both "command" and "server" in it*, after case, accents and signs are gone: the log says `a command on the server` for what was done there. Other names can still remind of it (`a comrnand on the server`); a record of the command has no address.
14. *A password that somebody who is signed in enters to confirm is counted apart from sign-ins*, with the same limits (5 for an account and an address, 20 for an address). Behind a container's port everybody can have one address, and 20 wrong sign-ins by somebody without an account stopped the work of an admin who was in.
    Whoever has a session can so guess five times more in five minutes.

**Rejected.** *A link or a code to set a password:* the server cannot send anything, so the admin would pass it on by hand like a password. *A password made up by the server:* it would have to be shown and passed on all the same. *Only advising the person to change it:* the log could not say
whether the admin still knows it. *Counting admins alone, without the rule on the own account:* it takes a mistake in the count to lock everybody out. *Unicode's table of look-alikes:* a file to keep up to date, for names on one site.

**Limits.** Whoever uses a given password first owns the account: the person then cannot sign in, and the log has `auth.password_chosen` with an address. An admin can always give a new password and so take an account over; the log says so, and the person notices.
**A stolen admin password (and code) now makes lasting admins**, changes roles and locks the others out one by one, without the server. The log and the list show it; what to do is in DEPLOYMENT.md. A second step for admins is the best protection.
While the events database cannot be written, no account is changed here, nor signed out: the command does it. While an older version runs, a given password alone signs in. A Latin name that looks like an old one in another script is not found.

**Cost of reversing.** Low: drop the routes, the module and the table. Accounts and passwords stay.

### ADR-0043: A helper on the server starts it after a reboot, and switches it only between versions prepared there
Built (2026-12-26), experimental, off until somebody installs it. The owner agreed to both parts on 2026-12-26. Tested with
stand-ins for podman and systemd with the power gone at each step (`tests/test_server_power_cuts.py`), and with the real ones in a rootless container that has systemd as its init
(`tests/server_helper_smoke.sh`, podman 6.2.1, podman-compose 1.6.0, amd64). **Not tried: the reboot or a power cut of a real computer, and the loss of what was not written out to a real disk.**

**Context.** Rootless podman does not start the server after a reboot (`podman-restart.service` takes only the policy `always`), and an update of the
server needed a terminal (ROADMAP.md, item 3). Whatever can replace the server's containers has all the rights of the account that owns them, so
the container that listens to the network must not have it.

**Decision.**
1. *One program outside the containers*, `scripts/server_helper.py`, as a systemd user unit of the account that owns the server. It has the rights that
   the account has anyway, listens nowhere, and no container gets podman's socket or a folder from it. `install` writes the unit, `remove` takes it
   away. Linger, without which nothing runs before a sign-in, needs an administrator: `install` prints that command and does not run it.
2. *After a reboot it starts the containers that ran before, as they are*, with `podman start`. Not with compose: that would make new containers if the folder
   had changed meanwhile, and could want an image that is not here. It notes what runs. What was stopped for more than a minute, while no command of
   `server_upkeep.py` worked, was stopped by somebody and stays so; what needs such a one stays off too, because podman would start both. "Another start of the
   machine" is the kernel's `boot_id`, so a restart of the helper alone starts nothing. What podman does not say is asked again: an empty list where something ran
   counts only after ten minutes, and a container whose dependencies are not told waits. A start that fails is tried for an hour, and then once an hour.
3. *A command that was cut off is ended first.* On a server with a helper, `server_upkeep.py` keeps a journal (`upkeep.json`) of `backup`, `upgrade` and `rollback`, whoever runs them, with
   what ran before. Everything is decided, done and written down under one hold of the lock. Three reviews found the same kinds of fault in several places, so there are four rules, each kept in
   one place (the docstring of `Upkeep` has them, a test looks that it stays one place):
   1. *A command has ended only when what ran before was seen to run again*, healthy, as one version, and that is on the disk before anybody is told. If it cannot be written, the command ends with
      status 3 and says what a reboot would do.
   2. *Only one function asks podman which containers there are.* One that has to be there and is missing in the answer is "not known", never "does not run". The helper asks again for as long as it lasts.
   3. *Without a person, a snapshot takes the place of the data only for the upgrade that made it, and only if nothing was stored since*: the number of events and the end of the audit log are those of the
      backup. No clock decides that, because a machine can be off for weeks and start with a wrong time. Everything that needs no snapshot is done all the same. If nothing was stored, the version before runs again.
      If something was, or that is not known, the upgrade is finished if the new version is healthy; else the version before runs if it accepts the data; else what is there runs, if it is one whole version, and a
      person decides. A server that is down is the last resort. If the folder or the settings were changed since, or three tries ended with an error, a person decides too.
   4. *What a snapshot does not have is written down before it takes the place of the data, and told when the way back ends, whoever ends it.* It counts as told when it is in `helper.log`, on the disk: a
      terminal can be gone unnoticed. Until then `status` names the file. Without a helper there is only the terminal.

   What somebody had stopped is stopped again afterwards. A command of a person that was killed is left to that person until the machine starts again. The rules of point 8 hold for the mending of a way back that the
   dashboard asked for. `install` is a person's word that the server is in order; it refuses if the settings name another version than the one that runs, because the next start by compose would switch.
4. *The dashboard can only ask, and only if the helper was installed with `--updates`.* The closed list: `backup`, `upgrade` (to the version that
   `server_upkeep.py prepare` built here), `back` (from the last upgrade that was asked for there, for 7 days). `prepare` is typed at the server. It notes the image's id, the
   id of the version it is for, and checksums of the compose file, the broker's and edge's settings, the scripts and the settings file. If any of
   it is different later, the helper refuses. It builds nothing, downloads nothing and deletes nothing.
   *A server from a bundle* (added 2026-12-28, experimental, tested with a stand-in for podman only): `prepare --bundle DIR` checks the bundle as
   `upgrade --bundle` does, loads its two images, gives the running broker a local name for the way back and notes the new broker's name and id.
   The switch reads no bundle: it takes that note, looks again at both images, the folder, the settings and the version that runs, and writes
   `SW_IMAGE`, `SW_BROKER_IMAGE` and `SW_PULL=never`. `after` in the note is the checksum of the settings as the switch leaves them, so that the
   way back is still offered. The browser brings no code: the bundle is carried to the server and prepared in a terminal.
5. *Two records in core's settings are the whole exchange*: `server_request`, one at a time, and `server_helper`, what the page shows. The helper reads and
   writes them every 15 seconds with `podman exec` and a fixed script. No new table: the schema stays, there is no list to fill, and the record that is kept is the
   audit log (`server.request` from the API with the actor, `server.result` from the helper).
6. *A request is a stranger's text.* The API asks for the account's password again, and a code with a second step, but whoever controls core's database needs neither. So the helper
   takes one of three words and a number from it, in a strict form, and compares the number with its own notes. No name, path, version or actor from there goes into a command, a path or a log.
   It is carried out once (its number is on the disk before the first step; if that cannot be written, nothing is done) and only within 10 minutes. So an older copy of the database brings none back.
7. *Limits*: one backup in 12 hours, one upgrade or way back in an hour, at most 8 backups of the helper on the disk (somebody has to delete some then), 2 GiB left free, at most 20 refusals a
   day in the log, whatever they are refused for; after those, a refusal that took a look at podman begins the pause of its kind like a request that was carried out. What stopped the server is always recorded. The times are in the helper's notes, not in the database.
8. *Stricter than the terminal*, because nobody reads the warnings: refused if any container was stopped by hand or taken away (`install` says that this is meant); if the way back would put the snapshot in the place of the data (that brings back what was
   deleted and undoes withdrawn consent); if the older version does not know the second step, the limits of accounts, or given passwords (ADR-0042),
   and some account has one of these.
9. *The page keeps asking while the server is away* and shows how it ended from the helper's report, which is written again after each restart. If no
   answer came to a request it says that this is not known, and looks. Every answer of the API carries a digest of the page's files, so an open page of the version before says so,
   for every role. It is not the version, because the page is handed out before the sign-in.

**Measured** (2026-12-26, in that container, with one simulated edge, on a busy workstation; "the power goes" is SIGKILL to all of it). From the click to the audit record: a backup 66 to 69 s, the
switch 78 to 82 s, the way back 72 to 75 s, a version whose dashboard does not start 263 s until the one before ran again. After the power went the dashboard answered 3 s after the start, and after a cut-off upgrade 8 to 12 s if it went back, also after 65 minutes without power. Every event that core had confirmed was there after
each step. In 300 s the helper with the podman commands that it runs took 5.3 and 7.5 s of CPU (two runs); core's container took 0.5 and 4.7 s more with it than without. What podman-compose does: it keeps a broker that did not change,
removes the edge, core and the dashboard and makes the edge first; `run` makes a container with the labels of the service, and only its name differs, so the helper goes by the name; it goes on if the helper that began it is killed.

**Rejected.** podman's socket in a container: whoever takes the API then has the account. `podman-restart.service` with the policy `always`: it starts what somebody stopped, and a server halfway
through an upgrade. A table of requests, as the plan had it: an upgrade of the schema for one row. Letting the dashboard name an image: any image on the machine would do. Fetching versions: that needs a signing
key and a source.

**Limits.** SQLite only. A podman-compose that goes on after its command was killed is not waited for. An edge that lost its power several times in 30 minutes waits some minutes before it starts, by its own rule. A server that was installed from a bundle and still runs without internet prepares only from a bundle (`--bundle`). What is stopped less than about a minute before a reboot is started again. A checkout
of a version without this script ends the unit's work until another checkout. Whoever controls core's database can have the one prepared version started, the way back taken, and a backup made, within those limits:
some minutes without a dashboard each hour. The checksums tell a change, not who made it.

**Cost of reversing.** Low: `python3 scripts/server_helper.py remove`, then drop the script, `serverhelper.py`, the two routes, the card and the journal in `server_upkeep.py`.

### ADR-0044: Alerts by mail are a second way out, through a mail server on the site

**Accepted for building** (2026-12-27), experimental. The owner decided point 6 that day; the other choices marked below
are not confirmed:
`signalweave_core/maildelivery.py`, [guide](ALERTS.md#send-alerts-by-mail). The second half of item 1 of the roadmap.
ADR-0028 and the owner's limits hold unchanged; this says only what mail adds.

**Decision.**
1. *Beside the HTTP address, not instead of it.* Settings, chosen rules, state, result and thread of its own, so that
   one can be a phone and the other a mailbox, and a mail server that hangs holds up neither the other way nor core. The
   logic of when to send is `delivery.Sender`, unchanged. *(Owner may want one list of rules for both.)*
2. *`smtplib`, `ssl` and `email` of the standard library.* The connection is made and checked as for HTTP (ADR-0028
   item 8) and given to `smtplib`, which looks up no name. It greets the server with the IP address, not the computer's name.
3. *STARTTLS, TLS from the start, or none.* Verified by name with the public authorities and the site's `ca.crt`, no
   switch to skip it. A password only with TLS, never a fall back. Ports 25, 465, 587 and from 1024.
4. *No 2 minute wait.* The wait of ADR-0028 is for a receiver that answers "OK" and drops; a mail server says with a
   code that it cannot take a mail. A mail that the server did not take for anybody, also because it greylists or is
   starting, is retried like any failure. One that it took for some recipients is not (item 7).
5. *The mail:* fixed subject (no zone on a lock screen), the text format's words, no recipient in any header,
   `Auto-Submitted`, the same `Message-ID` for a repeat. *(Owner may want the content in the subject, or a named To.)*
6. *Recipients are not restricted to a domain.* The limit "only the site's own network" is on the server that core
   connects to. What that server relays is outside what core can know. The page, the guide and T35 say so.
   Decided by the owner on 2026-12-27: any recipient is allowed, instead of a list of domains kept on the server.
7. *A server that refuses some recipients* but takes the mail counts as delivered: a retry would send it again to the
   others, and there are no retries for each recipient. **A refused one does not get that alert, also when the refusal
   was temporary (a 4xx code, as greylisting gives for each recipient), and there is no advisory**, however often it is
   refused. Only the line under "Send alerts by mail" says how many were refused at the last mail. All refused is a
   failure: retried, and after 3 an advisory.
8. *Another server or port, or another list of recipients, begins afresh:* nothing from before goes to a new reader.
   Another password, user name, sender or security does not, so that a corrected password brings what waited.
9. *Going back* to a version without mail loses nothing: the rows `alert_mail*` of `settings` are not read by it, the
   schema stays 1 (ADR-0026). Mail stops while it runs. After going forward again, what arrived in the last 24 hours and
   is due is mailed; a rule changed or quiet hours changed meanwhile are not known to the mail side.

**Cost of reversing.** Low, as for ADR-0028: drop the module, the routes, the form and the rows. Mails stay where they went.

### ADR-0045: The anti-stalking tool suite works from activity and registered devices, never from other people's identifiers

**Status:** accepted 2026-12-27. **Context.** An operator wants to know whether they are being tracked, also by devices
that phones do not warn about. The direct way, keeping radio identifiers and matching them over time and place, would
track everybody who comes near.

**Decision.**
1. The suite ([ANTI-STALKING.md](ANTI-STALKING.md)) is built from counts, radio signal strength, devices that the
   operator registered, the box's own movement, and records for handover.
2. No identifier of an unregistered device is kept, counted, sent, followed over time or taken from another tool. The
   presence sensor reads the addresses on the local network, compares each with the registered ones by a keyed hash and
   discards the rest at once (how many there were is kept, if ADR-0048 is turned on); nothing else looks at one. The check on incoming data knows fields and formats, not every
   way of writing a value ([PRIVACY.md](PRIVACY.md), limits).
3. Where unregistered devices are told at all, it is as one yes or no, of which only the latest is kept: no history that
   could be laid beside counts of people or vehicles. **Replaced by ADR-0048** (2026-12-28): the times and the number are kept.
4. Nothing is classified as following or not belonging. A person draws that conclusion from the records.
5. A search for a hidden transmitter is a signal strength meter for the operator's own property, receive-only.
6. What a moving box does differently is written on the node, in the sensor's own settings. The server cannot set it.

**Consequences.** The suite cannot say that the same device was near twice, so it cannot detect a follower by itself,
and it says so. The identifier check and the rules of AGENTS.md are unchanged.

**Cost of reversing.** High for item 2: it would need another ADR, the owner's approval and new rules for retention,
access and consent.

### ADR-0046: A node can tell that it moves, and its sensors take other settings by themselves

**Status:** accepted 2026-12-27, experimental. **Context.** A box that travels in a car needs other radio settings than
one at home, and what it reads on the road must not count as what is usual at home.

**Decision.**
1. A GPS with `motion = true` (off by default) says `moving` from the receiver's speed, with two thresholds and hold
   times. It needs no position. A short gap changes nothing; after `lost_after_s` without a speed it counts as
   standing, so that a lost fix or a failed GPS cannot leave the node on the road for good.
2. The node tells every sensor that runs inside it; plugin sensors are not told. The radio takes the `mobile` table of its own block in `edge.toml` (bands, period,
   gain). No sensor is stopped or swapped, and the server cannot set the table. Swapping prepared sensors (ADR-0031)
   was not used: a bad driver setting would then restart the node into it again every time it moved.
3. Radio readings taken while moving carry `moving`, and the baseline leaves them out.
4. `moving` is not in the event lists that viewers get. They can still infer it from band names and timing.

**Consequences.** A server older than this refuses events with `moving`, so it is updated first. When a box stops, it
counts as moving for `still_after_s` more; when it starts, and until there is a fix, it counts as standing, so the
first readings of a journey can reach the baseline.

**Cost of reversing.** Low: drop the key, the setting and the table. Schema stays 1.

### ADR-0047: A sweep is a signal strength meter for one's own things, started as a prepared setting

**Status:** accepted 2026-12-27, experimental. **Context.** A hidden tracker of an unknown kind can at best be found by
the energy it sends, with the antenna close to it.

**Decision.**
1. The radio adapter has a `sweep` table (bands, period, gain, duration). For that duration after it starts it sends
   `rf.sweep` of those bands: band, centre, level, busy share. Energy only, no spectrum, nothing demodulated. Between
   them it measures its usual bands as often as ever. Fixed gain is required. A band set by hand is tuned an eighth of the
   sample rate above its centre, so that the receiver's own spike, which is left out, is not on the frequency asked
   for. A region's bands are read slice by slice, moved every other pass so that each spot and edge is heard.
2. It is started by choosing a setting (ADR-0031). No new kind of command. A radio with a fixed gain offers one
   `scan-<region>` setting for every region by itself, without the node's owner preparing it: the country is picked on
   the Radio page when somebody searches, and can be anywhere. It stays receive-only and takes the password. These do
   not count towards the node's own limit of settings. It ends by itself after `for_s`
   (1800, at most 7200) on a monotonic clock.
3. An event type of its own: operators only, `short` retention, not in the radio baseline or the Radio charts. A round of the sweep
   changes nothing of the sensor's health, which everybody signed in can see: a band it cannot read is logged, and the
   usual rounds are what report a failed radio.
4. The quiet reading and peaks live in the open page. Core judges nothing and raises no alarm.
5. Age is judged by when a reading arrived and how long it took, per node, radio and band. A failed or late one is
   shown as no reading, never as the level.

**Consequences.** It does not find a tracker that is silent or never sends, or one on a band that is not set, and says
so. A server older than this refuses `rf.sweep`.

**Cost of reversing.** Low: drop the table, the event type, the route and the card. Schema stays 1.

### ADR-0048: Unrecognized devices are recorded with the time, and shown where the node was

**Status:** accepted 2026-12-28 by the owner, experimental. It replaces the "latest only" rule of ADR-0045 item 3.

**Context.** The owner wants to see when something that they did not register was on a node's network, and where the node was.

**Decision.**
1. The presence sensor, when `report_unrecognized` is set, counts in each reading of its neighbour table what is not enrolled, and sends
   `presence.unrecognized` with `present` and `count` of that reading, at once when it rises and otherwise every 5 minutes; "none" only `away_after_s` after the
   last one was found.
   It holds no address and no hash of one between readings. It says "none" only after watching and only while something enrolled is seen.
2. These are ordinary events with `standard` retention, read by operators and admins, deleted and exported like other events, and never
   sent out by an alert rule.
3. The position is not part of them. When the dashboard asks, core takes the node's own GPS fix nearest in time (within 2 minutes; simulated
   never places real). The map is drawn by the page and has no streets: nothing is fetched from outside.

**Still not built.** Nothing that tells one unrecognized device from another, so nothing can say that one was seen before or follows anyone.

**Consequences.** The store now holds when unregistered devices, a visitor's for example, were there. It only sees devices that joined the
node's network.

### ADR-0049: The timeline sets known things side by side and judges none

**Status:** accepted 2026-12-27, experimental. **Context.** To see whether something recurs, a person needs movement,
radio levels, counts and their own devices over the same time.

**Decision.**
1. `GET /api/timeline` reads stored events and camera coverage into 96 cells. Nothing new is stored.
2. A cell that nothing is known of is not drawn as quiet, standing or away.
3. No row is derived from another and nothing is scored. Anything unregistered is not on it (ADR-0045 item 3).
4. Operators and admins only, not accounts limited to places. No coordinates.

**Consequences.** Its coarse cells show that things happened in the same quarter hour, not that they belong together.

**Cost of reversing.** Low: a route and a tab.

### ADR-0050: Handover bundle

**Status:** accepted 2026-12-27, experimental.

**Context.** A person who believes they are followed may need to give what was recorded to somebody else, with what it
can and cannot show. An export has the events only.

**Decision.** One zip for a period: events, coverage, the period's audit records about data and sensors (without names or addresses), a README in plain words, an empty
incident log, files the person adds on the command line, and a SHA-256 manifest whose own checksum is written in the
audit log. It is built whole before it leaves; a deletion during the building stops it. No signature, no timestamp
service, no network call.

**Consequences.** The checksums show that nothing was changed after the bundle was made, not that the records are true:
whoever runs the server can change them beforehand. Building needs free disk beside the database for the period.

**Cost of reversing.** Low: one module, one route, one button.

### ADR-0051: Advisories stand beside the needs-attention list; the edge backs off its own crash loop
Accepted (2026-12-18, W11). Builds on ADR-0018 and ADR-0019 and changes neither.

**Advisories, not issues.** Two new things are worth a person's look but do not fit the list's state machine: an
edge process that keeps crashing, and a baseline whose recent weeks differ from its history. An issue has a raise
time, a clear hold, a witness, an ignore and a place in the time table of `attention.py`, and every one of those is a
way to be wrong about a clock. An advisory has none of them: `GET /api/attention` computes it again on each request
from stored data (the node's own latest `node.status`; the daily arrival counts) and it is gone when the data stops
saying it. The closed cause list is `ADVISORY_CAUSES`, apart from `ATTENTION_CAUSES`, so the fuzz model, the
mutants and the time table are untouched. The price: no ignore, no history ("since when"), and an advisory
reflects only the latest report, so a node that goes silent has it hidden (its `node_offline` item speaks) and a node
in maintenance too. The cost of reversing is low: a field of one route and a list of two causes.

**One answer to "is anything standing?".** The dashboard, Home Assistant and Prometheus must not disagree. Rule: an
advisory is not a problem, but no summary signal may say "clear" while one stands. The dashboard says "No problem is
flagged, but there are advisories below" (not the green "Nothing is currently flagged"); `needs_attention` in Home
Assistant is on for any problem, warning or advisory, with an `advisories` number to tell them apart; Prometheus
`signalweave_attention_status` has a state `advisory` that replaces `clear` and `ignored` (never `checking` or
`attention`) while one stands. Home Assistant computes the drift advisory itself with the same function and the same
5-minute keep as the dashboard (a failing check counts as none).

**The loop guard.** Restarting a crashed edge is the service manager's job (systemd `Restart=on-failure`, compose
`restart: unless-stopped`); the edge adds a memory of its own starts (a small file beside the spool; wall-clock UTC
stamps, ages by `seconds_since`, a stamp ahead of now is dropped so a stepped clock fails open) and, from the third
unclean start in 30 minutes, waits 10 s, doubling to 300 s, before it uses the broker or a device. It reports the count
and the wait in `node.status`, which is the whole of its connection to core. A SIGTERM stop is clean and counts for
nothing. A configuration that cannot be used exits 78, which the shipped systemd unit does not restart
(`RestartPreventExitStatus=78`). A plugin that failed a sandbox check is never started again by the isolated adapter
until the edge itself restarts (before this change it was spawned again every `restart_after_s`); the guard never
restarts anything.

**Experimental, judgement.** The drift thresholds (14 days against at least 28 earlier, half, 20 arrivals) and the RF
baseline (7 days per hour cell, 4 spreads, 6 dB) are choices, not tuned values, and neither has been run on real data;
the RF baseline reads stored `rf.band_power` summaries only, in UTC hours, and claims nothing about a radio.

<a id="adr-0052"></a>
### ADR-0052: Owner controls and recurring observations for incident review

Accepted by the owner on 2026-12-29 in [North Star v1.1](NORTH-STAR.md).
The owner needs to review repeated concerns during travel while home monitoring continues.
Extend ADR-0049 with source-linked journey reviews. Keep the original observations and
distinguish a reporter's warning from an inference. Carry forward ADR-0048 for unknown
devices. Only revocable enrolled references support equipment recurrence. Compute counts
from authorized, unexpired events so withdrawal reaches derived views. No identity graph.

Always classify coarse clothing colors during person detection. Store only event labels,
subject to the same access and lifecycle as the observation. Color can be wrong and repeated
colors cannot identify a person. Upgrade servers before nodes for additive metadata.
Keep recording, retention and owner location history configurable with §9 defaults and safeguards.

The sole exception to earlier receive-only policy is a future separate, explicitly authorized
transmit mode subject to every §8 interlock. Acquisition remains receive-only. Unsupported
hardware stays disabled. No approval to operate a transmitter or change the running receiver
is implied. Record hardware evidence separately. Roll back by disabling new producers before
restoring earlier consumers and retain historical measurements.

<a id="adr-0053"></a>
### ADR-0053: Keep manual travel reports outside household history

2026-12-29. Experimental. A household administrator can read household exports. The owner
needs a narrower boundary for personal safety marks. Use an opt-in SQLite journal in a
private directory. Bind it to a dedicated administrator name and current credential salt
through local provisioning. Check a live browser session and the binding inside the journal
transaction. Credential changes require deliberate local recovery. The host operator is trusted.

Commit a manual transition and revision together. Preserve current state across history
expiry. Keep the active review separate from historical warnings. Use random report IDs for
idempotent, bounded handoff and reserve capacity for manual actions. Copies remain sensitive
and unverified. Keep them out of the event bus, household exports and automated backups.
See [operation, limits and rollback](PRIVATE-JOURNEYS.md). Automatic pairing remains open. See ADR-0054 for local GPS.

<a id="adr-0054"></a>
### ADR-0054: Keep portable GPS coverage in the private journal

2026-12-29. Experimental. An explicitly started worker consumes the local gpsd feed.
Use an exclusive worker lock and poll outside the journal transaction. Check the control
revision again before commit so a racing owner action takes precedence. Keep the home
center in a separate protected file. Process coordinates and accuracy locally, recording
only coverage intervals, segments, movement categories and minimal recovery state.
A local clock gap breaks coverage. An ambiguous boundary resets the home dwell timer.

Extend existing private journals transactionally on first use. No household envelope,
spool or export changes. Expire coverage with the journal. Older binaries ignore these
tables and cannot coordinate with the new worker. Stop it before rollback. See the
[operator guide](PRIVATE-JOURNEYS.md) for lifecycle and manual overrides.

<a id="adr-0055"></a>
### ADR-0055: Host correlates accepted observations; plugins are raw feeds

2026-12-30. Accepted by the owner in [North Star v1.2](NORTH-STAR.md). Experimental.
SignalWeave is the correlation and visualization layer for finding patterns in people and
selectors. Optional plugins, including the wireless identifier set, SDR rotation and the
separate video/appearance workflow, are raw data feeds maintained and released separately
from this GitHub repository. The host consumes only accepted events and works without
plugin code, receivers or network access.

Correlation presents recurring observations over time, distance and direction, including
different GPS coordinates, as inspectable “seen again” patterns with coverage, uncertainty
and source lineage. It serves **macro** analysts who extract meaning across longer histories
and sites, and **tactical** analysts who answer questions such as “Was I followed today?”.
An appearance match is not an identity match. Production profiles retain no raw identifiers,
so selector recurrence there needs an approved minimized projection; lab identifier events
remain experimental. No persistent identity graph is built. ADR-0058 later permits bounded,
inspectable same-person or same-vehicle association probabilities within a review window
without relaxing these identifier or identity-graph bounds.

**Consequences.** Correlation algorithms, views and exports belong here; driver, decoding
and capture work belongs in plugin repositories. Consumers need a compatible host release
for new event types or metadata keys, and older cores still refuse unknown events. The cost
of reversing is moderate: the data contract and visualization layer are shared, while the
plugin repository boundary remains a release and ownership choice.

<a id="adr-0056"></a>
### ADR-0056: Main repository analyzes synthetic data; plugins do the heavy lifting

2026-12-30. Accepted by the owner in [North Star v1.3](NORTH-STAR.md). Experimental.
The GitHub main repository is developed, tested and demonstrated for correlation and
visualization against accepted events and synthetic data. It must remain usable by
**censored models**: analysis paths need no plugin checkout, live receiver, hardware, raw
identifier capture or external network. Synthetic fixtures keep `provenance.synthetic = true`.

Optional plugin repositories own the **heavy lifting** — receivers, hardware I/O, decoding,
real capture parsing, packaging and releases — and are maintained separately by
**uncensored models**. Only schema-valid accepted events cross back to the host. The host
stays independent, so a plugin release or missing plugin never blocks visualization.

**Consequences.** Censored-model changes stay within synthetic tests and host analysis.
The host adds event types or metadata keys with synthetic tests and a compatible release
before plugins rely on them. Real captures stay in plugin work until represented as accepted
events. The cost of reversing is low to moderate: repository ownership, test fixtures and
model routing can change without changing the event contract.

<a id="adr-0057"></a>
### ADR-0057: Synthetic Multi-INT fusion review over accepted events

2026-12-30. Experimental. SignalWeave's host correlation is demonstrated offline from
synthetic accepted events without a plugin checkout, receiver, hardware, raw capture or
network. A deterministic scenario sends plugin-shaped identifier events alongside GPS,
camera, enrolled-reference, contact, RF and weather observations through the real edge,
privacy filter, spool and core path. Lab keeps synthetic wireless identifiers; production
drops them before spooling and records hashed `audit.privacy_drop` events. The generated
lab and production reviews, JSON read model, summary and checksum manifest contain no raw
identifier values in production.

The pure `signalweave_analytics.fusion` read model keeps appearance, enrolled-reference
and lab-selector patterns separate, reports source lineage, straight-line distance,
direction, GPS gaps and ambiguity, and never claims identity. ADR-0058 adds a bounded,
inspectable association probability over the same accepted events without relaxing the
no-identity-graph or production identifier rules. Copies of one report do not
corroborate each other and withdrawal clears linked enrollment history. The generated
HTML pages are static reviews, not a replacement for interactive dashboard workspaces.
The CI workflow pins its actions and uses the network only for checkout, setup and artifact
upload. See [Multi-INT fusion](MULTI-INT-FUSION.md).

**Consequences.** Analysis changes stay synthetic-data friendly and verifiable by censored
models; real capture remains plugin work. Selector recurrence in production needs an
approved minimized projection. The cost of reversing is low: the review files and CI job
are additive to the event contract and existing dashboard.

<a id="adr-0058"></a>
### ADR-0058: Bounded device-to-person and device-to-vehicle association is allowed

2026-12-30. Accepted by the owner in [North Star v1.4](NORTH-STAR.md). Experimental.
SignalWeave's program purpose includes taking accepted selector observations (such as MAC,
IMSI, IMEI or TPMS identifiers) and associating them with person or vehicle observations
over time and space. This owner-approved exception supersedes the older blanket rule in
`AGENTS.md` against linking unknown devices to people or vehicles. The host may return a
bounded, inspectable **same-person** or **same-vehicle** association probability within a
review window, with cited source lineage, sequential evidence, uncertainty, coverage gaps
and alternative explanations.

The exception does not relax identifier retention or minimization: production profiles
still retain no raw identifiers; lab identifier events can support the association; a
production selector association needs an approved minimized projection. Associations
never assign a persistent person or vehicle ID, merge observations transitively into an
identity graph, state that a selector proves identity, or turn the result into a stalking
probability. Original appearance, vehicle and selector observations remain separate, and
an association record references them.

**Consequences.** Host correlation can now serve the program's core goal directly while
preserving fail-closed privacy and inspectable evidence. The cost of reversing is low:
association records are derived read-model output and do not change the event contract
or production identifier retention.

## Open questions
- Zone polygons are in image space; world-space mapping would be needed for speed or distance.
- Clock reconciliation across nodes with `timestamp_uncertainty_ms`.
- Whether to move detection to a server and ship frames over the LAN (privacy cost) or keep it on the Pi.
