# Event schema v1

Machine-readable: `packages/event-schema/signalweave_events/schemas/event.v1.json` (JSON Schema 2020-12,
`additionalProperties: false` at the top level; type-specific data lives in `metadata`).

| Field | Notes |
|---|---|
| `event_id` | Unique; dedupe key. Deterministic in simulations; UUID4 hex otherwise. |
| `schema_version` | `"1.0"`. Older payloads pass through `migrate()` first. |
| `sensor_id`, `node_id` | Source adapter instance and edge node. |
| `event_type` | Dotted lower_snake, e.g. `vision.vehicle.entered`, `rf.band_power`, `gps.fix`. |
| `timestamp` | RFC 3339 UTC with `Z`. |
| `timestamp_uncertainty_ms` | Clock-quality bound (GPS+PPS ~1 ms; unsynced much larger). |
| `zone` | Property zone name or null. Masked zones are dropped at the edge. |
| `confidence` | 0..1 detection confidence. Always 1 for the crossings of a line. |
| `quality` | `{score 0..1, flags[]}`; flags come from the closed list under [Quality flags](#quality-flags). |
| `stage` | `raw | normalized | derived | aggregate | audit`. |
| `retention_category` | `ephemeral(1d) | short(7d) | standard(90d) | long(730d) | audit(365d)`; defaults configurable. |
| `privacy_class` | `public | operational | sensitive | identifier`. **`identifier` is rejected in production**; the lab profile accepts identifier events, with real ones still checked against the allowlist. |
| `provenance` | `{adapter, adapter_version, synthetic, chain[]}`. Chain grows as stages transform an event (not yet populated beyond the origin). |
| `metadata` | Type-specific; allowlisted per event type at the edge and in core. |

## Registered event types

Production accepts only these, with only these metadata keys
(`signalweave_events/privacy.py` is the source of truth). **There is no free-text field:** every value is
a finite number, a boolean, a member of a fixed list (state, direction, category, colour) or a short
label of a fixed shape. Zone, sensor and node names have their own fixed shapes.

Required keys, without which an event is refused: `fix` (gps.fix); `band`, `power_dbm`, `noise_floor_dbm`, `occupancy` (rf.band_power);
`band`, `bins_dbm` (rf.spectrum); `band`, `power_dbm` (rf.sweep); `temp_c` (weather); `name`, `open` (contact); `enrollment_ref`,
`present` (presence.enrolled_device); `present`, `count` (presence.unrecognized); `state` (sensor.health); `adapter`, `synthetic` (sensor.adapter); `polygon` (sensor.zones); `view` (sensor.view);
`option`, `synthetic`, `chosen` (sensor.option); `seq`, `result` (node.command); `remote_settings`, `commands_refused` (node.status);
`switchable`, `last_switch` (node.software); `kind` and the matching identifier key (wireless.identifier_observed: `mac` for the MAC kinds, `imsi`, `imei`, `suci`, `guti`, `tmsi` or `tpms_id`); `track_id` (vision, except motion and the crossings of a line).

| Type | Metadata |
|---|---|
| `gps.fix` | fix, pps, lat, lon, satellites, clock_offset_ms, moving (only from a GPS with `motion = true`, ADR-0046; not shown to viewers) |
| `rf.band_power` | band, center_hz, bandwidth_hz, noise_floor_dbm, power_dbm, occupancy, moving (true on readings taken while the node moved, else absent; kept out of the radio baseline) |
| `rf.spectrum` | band, center_hz, span_hz, bins_dbm[], moving (as above) |
| `rf.sweep` | band, center_hz, power_dbm, occupancy, band_count (bands of this sweep, so that a missing one shows): one level of one band while the radio sweeps (ADR-0047, experimental). Operators only; kept as `short` at most |
| `weather.observation` | temp_c, raining, humidity_pct |
| `contact.state` | name, open |
| `presence.enrolled_device` | enrollment_ref, present, withdrawn (core then erases that ref's history) |
| `presence.unrecognized` | present, count (both required): whether anything not enrolled was on the node's network, and how many at once; nothing about which (ADR-0048) |
| `vision.motion.detected` | area_fraction |
| `vision.{vehicle,person,animal,package}.{entered,exited}` | track_id, direction, dwell_s; vehicle: category, color; animal: category; person: upper_color, lower_color |
| `vision.person.detected` | track_id, direction, dwell_s, upper_color, lower_color |
| `vision.{vehicle,person,animal}.{crossed_in,crossed_out}` | none: any key is refused, a `track_id` too. The envelope `zone` is the name of the line, and one without it is refused; the timestamp is that of the step over it. "In" is towards the right hand of whoever goes from the first point of the line to the second in the picture. Experimental, only from a camera with a line (ADR-0038). They are no arrivals: no count of zones, days or visits takes them |
| `sensor.health` | state (ok, degraded, failed, recovered, disabled: switched off from the dashboard, repeated as a heartbeat), error (exception class name), consecutive_failures, started (first heartbeat after a restart; a sensor still on its first measurement sends none until it has one), poll_ms (time the last poll took) |
| `sensor.adapter` | adapter, version, synthetic, requires_hardware, timestamp_precision_ms, vision_events, vehicle_events (whether the sensor can emit `vision.*` and `vision.vehicle.*` events; the learning-progress card uses them), settings (experimental; optional; `set-` and 12 letters from `g` to `v`, so that it cannot spell a MAC address: a hash that tells one set of detector or radio settings from another and holds none of them. A camera: detector, the model's content, threshold, frame rate, track settings. A radio: the configured bands, gain and measuring settings; not how often it measures, the sweep or moving tables, or the driver. A change between two of them is listed for operators; a node that begins to send it has not changed anything. A server older than this key refuses the whole event, so upgrade the server first); sent at start and hourly |
| `node.command` | seq, result (applied, rejected), reason (invalid_setting, unsupported, expired, failed). The node's answer to a settings command; core closes the command with it. A person is shown it as a push result from a closed list: applied (`applied`), refused by the node (`rejected`, with its reason), no answer yet (still pending), timed out (`expired`: core gave up waiting), replaced (`expired` with the reason `replaced`: a later switch-off went first); no new key, the words are `PUSH_RESULTS` in `signalweave_events/commands.py`. A revert is an ordinary settings command (ADR-0020), so it is answered with the same event |
| `node.status` | remote_settings, commands_refused (both required), refused_bad_signature, refused_bad_format, refused_wrong_node, refused_replay, spool_backlog, spool_evicted, privacy_dropped, started, instance, session_takeovers, boot, seq, restarts_recent, restart_backoff_s, spool_held, spool_fault, events_lost, spool_damaged. The edge supervisor's own state (`sensor_id` `<node>-supervisor`), sent at start and every 5 minutes; counts run since the process started; masked-zone drops excluded from privacy_dropped. instance is a random number made once per install (ADR-0016), 0 if none; it is not a device identifier. session_takeovers counts broker disconnects because another client took this node's session. restarts_recent counts the earlier unclean starts of the edge process in the last 30 minutes (its loop guard, ADR-0021) and restart_backoff_s the seconds it waited before this start; both are absent from a node that runs no guard. spool_held is the number of events that are in memory only because the node's spool takes no writes, and spool_fault says why (ok, full, unwritable, damaged; damaged also after a damaged spool was replaced, until the process ends). events_lost (dropped from a full spool or from memory before core confirmed them; some may have arrived) and spool_damaged (damaged spools set aside; what they still held is not in events_lost) are totals since the install, which outlive a restart (ADR-0025). boot is a random number made at each process start and seq counts that process's reports. Core reads only the supervisor's reports: it takes the run (boot) of the latest to arrive, and of that run the highest seq among the last 12 arrivals, since a deferred report is retried and arrives late. A report without them counts by arrival alone. Not a sensor's sign of life; operators only |
| `sensor.zones` | polygon (flat x,y list in 0..1 image coordinates); envelope `zone` is the zone name. One per zone, hourly. Privacy masks are never sent |
| `sensor.lines` | either count (0 to 4: how many lines the camera reports; without `zone`), zones (experimental: how many zones, by name, the report has; without `zone`, on an event of its own, from a sensor whose zones can be set) or points (x1, y1, x2, y2 in 0..1 image coordinates; the envelope `zone` is the name of the line). First the count, before the zones, then one for each line, hourly and at a change. A camera that can count at lines and has none sends the count 0; one that cannot, or whose node is too old, sends nothing (ADR-0038). By the count core sees that one is still on its way, and by zones that a zone is: such a report is not certain, no change of zones is taken (so no revert starts from a part), and the camera's setup is not judged by it. A zone that the node's own filter refuses (more than 1024 corners) is not counted. A report without zones is from a node too old to say them, and core takes what came; but if the report before it, or one that came within two hours of it, said them, it broke off and is not certain either (so also for up to two hours after a node goes back to older software). Two gaps remain: a camera's first report with the number, broken off before it, is taken for whole; and for the camera's setup only a report that has the number is held back. A line with a name from `masked_zones` is neither sent nor counted. Kept as long as `sensor.zones`; operators only |
| `sensor.view` | view (required: `ok`, `learning`, `not_checked`, `dark`, `blocked`, `moved`, `other_view`), for_s (how long it had been so when the report was made, at most a day), learned (`start`, `person` or `error`: only on the first `ok` after the camera learned its view anew). `ok`: none of the checks that are on finds a fault; `not_checked`: nothing could be compared. What a camera says of its own view (experimental, off by default, ADR-0035): on a change, at most every 10 minutes, and hourly (a fault that was over by then comes with it, stamped with its end); refused after the consent for the camera has ended, and removed by Forget, but not by Forget for a zone; no zone, no number about the picture. Operators only. A core before ADR-0035 refuses it as `unregistered_event_type`, which changes no count |
| `sensor.option` | option, synthetic, chosen (all required), adapter, fallback. One per choice that can be made for a sensor in the dashboard (ADR-0031, experimental), sent with the sensor's description and hourly, by a node that has options and a command key. `option` is a label without 12 hex digits in a row, `installed` or `absent`; `adapter` is one of camera, gpsd, sdr, sim-vision, sim-gps, sim-sdr, sim-weather, or null for `absent`; `chosen` marks the one in use; `fallback` the one that the node gave up because it kept crashing. Never a setting. Kept as long as `sensor.adapter`; operators only |
| `node.software` | active, previous, staged, switchable, last_switch, last_to, reason, boot, seq. The versions of the software on a node installed with `--remote-updates` (ADR-0037, experimental), sent by the edge supervisor at start, on a change and hourly; no other node sends it. Each version is `src-` and 12 hex digits, from a checksum of its files when `pi_deploy.py` chooses the name, or null: `active` runs, `previous` and `staged` can be switched to (null also if they cannot). `last_switch` is none, trying, done or went_back, `last_to` where it led, and `reason` (not_delivered, not_started, interrupted, refused) why it went back. `boot` and `seq` order the reports as for `node.status`. Never a path, an address or a name. Kept as long as `sensor.option`; read by operators, admins, and an API token with an operator's view and single events |
| `audit.privacy_drop` | reason, dropped_event_type, dropped_event_id |
| `wireless.identifier_observed` | kind (required: wifi_mac, bt_mac, ble_mac, imsi, imei, suci, guti, tmsi or tpms_id), and the matching identifier key (required): `mac` for the three MAC kinds (lowercase colon-separated), `imsi` (14–15 digits), `imei` (15 digits), `suci` (`suci-0-<mcc>-<mnc>-<rind4>-<schid>-<hnpkid>-<output>`; scheme 0 decimal MSIN up to 15 digits, schemes 1–2 even-length lowercase hex), `guti` (`guti-<mcc>-<mnc>-<6 lowercase hex AMF/MME id>-<8 lowercase hex TMSI>`), `tmsi` (8 lowercase hex digits, or 12 for 5G-S-TMSI), or `tpms_id` (8 lowercase hex digits); optional rssi_dbm. Envelope: `stage = raw`, `retention_category = ephemeral`, `privacy_class = identifier`. Production drops it; the lab profile validates the envelope and metadata for both synthetic and real captures (experimental, optional identifier plugins). No other identifier key may be present for a kind, and no other metadata key is accepted. `provenance.synthetic` must be true for simulated values and false for real captures. Lab identifier events can support the bounded same-person or same-vehicle association probability (North Star §7, ADR-0058) |

Fixed lists: `fix`: none, 2d, 3d. `direction`: left, right, up, down, stationary, inbound, outbound, unknown. Vehicle `category`: bicycle,
car, motorcycle, bus, truck, sedan, suv, pickup, van. Animal `category`: bird, cat, dog. `color`: white, black, gray, silver, red, orange,
yellow, green, blue, purple, unknown. `kind` of `wireless.identifier_observed`: wifi_mac, bt_mac, ble_mac, imsi, imei, suci, guti, tmsi, tpms_id.
`reason` of `audit.privacy_drop`: identifier_blocked, unregistered_event_type, unregistered_metadata,
invalid_label.

`*_dbm` values are only absolute if the SDR is calibrated; otherwise they are dBFS and carry the
`uncalibrated` quality flag. To add a type, add it to `EVENT_TYPES` with a test.

### The settings command

A command from core to a node has `set` with the closed keys `adapters`, `zones`, `lines` and `options` (and core's own `real`, `zones_for`, `was`),
or `release` alone: `{"from": "src-<12 hex digits>", "to": ...}`, two versions of the software on the node (ADR-0037, only with `--remote-updates`).
`lines` is `{"<sensor>": [{"name": "Gate", "points": [[0.1, 0.6], [0.9, 0.6]]}]}`: 0 to 4 for a camera, at least 0.05 long, with names
as for zones, and none that a zone of that camera has. What is sent replaces all lines; `[]` takes them away. A node before ADR-0038 refuses the whole command (`invalid_setting`).

**Upgrade the server first.** An older core refuses the crossings and `sensor.lines` as `unregistered_event_type`, and what it refused is lost.
A node says `sensor.lines` with the count 0 also without a line, so an older core refuses one event an hour for each such camera and adds one audit record for it.
An older core also refuses the event that says how many zones there are (`unregistered_metadata`): that one event an hour, the zones arrive as before.

## Quality flags

The list is closed (`QUALITY_FLAGS` in `signalweave_events/privacy.py`): an event with any other flag is
refused at the edge and in core with the reason `invalid_label`. To add a flag, add it there with a test
and a row here, and upgrade core before the edges that send it.

| Flag | Meaning |
|---|---|
| `no_fix` | The GPS receiver has no position fix. |
| `uncalibrated` | RF levels are dB relative to the ADC full scale, not absolute dBm. |
| `overflow` | The radio reported lost samples during the measurement. Score 0.5 or lower. |
| `rate_corrected` | Samples arrived repeated (each several times in a row, or blocks padded by holding the last value); the repeats were removed before measuring. Score 0.8 or lower. |
| `rate_suspect` | Samples repeat in a way that cannot safely be undone (no clean pattern, or a clipped input); nothing was removed and the RF figures may be wrong. Score 0.5 or lower. Repeats no more than chance gives (very quiet input) are not flagged. |

## Needs attention causes (derived, not an event key)

`GET /api/attention` names each problem with a `cause`. No event carries it: core derives it from `sensor.health`,
`node.status`, `node.command` results and its own audit records, so there is no envelope change and no schema version
bump. The list is closed (`ATTENTION_CAUSES` in `signalweave_events/privacy.py`, tested in `tests/test_attention.py`);
the text for each cause is fixed (`TEXT` in `signalweave_core/attention.py`: one sentence and one fix step), and nothing
a node or adapter wrote (an error message, a name) is copied into the output. To add a cause, add it in both places with
a test, a row here and a row in docs/DEPLOYMENT.md, "Needs attention".

| Cause | Severity | Derived from |
|---|---|---|
| `node_offline` | error | no `node.status` or `sensor.health` from the node for 15 minutes |
| `ingest_silent` | error | at least 2 nodes (and at least half of the nodes heard from in the last day) went silent within 5 minutes of each other: the cause is probably the broker or core, not each node. It has no node (`node` is null); the nodes stand under it with a count |
| `node_conflict` | error | the node's recent reports alternate between install numbers (ADR-0016) |
| `failed` | error | the sensor's latest `sensor.health` state is `failed`, with no error class |
| `adapter_error` | error | `failed` or `degraded` with an error class that is none of the next four |
| `device_missing` | error | the error class is `FileNotFoundError` or `NotADirectoryError` (and two like names) |
| `device_unreachable` | error | the error class is `ConnectionError`, `TimeoutError` or a connection subclass; a bare `OSError` is `adapter_error`, as it is also a full disk or an I/O error (a camera that cannot be opened, a stream or daemon that does not answer) |
| `permission_denied` | error | the error class is `PermissionError` |
| `state_unreadable` | error | the state is `disabled` and the error is `StateUnreadable`: the node could not read what was set (`remote.json`) and switched its real sensors off (ADR-0031). It ends when somebody switched the sensor on, or off again. Older cores show the sensor as switched off, and no item |
| `picture_frozen` | error | the error class is `PictureFrozen`: a camera with `view_checks = ["frozen"]` keeps sending the same picture (experimental, ADR-0032). Core before ADR-0032 shows `adapter_error` |
| `degraded` | warning | the latest state is `degraded`, with no error class |
| `no_data` | warning | the latest health report is `ok` or `recovered` and over 15 minutes old |
| `clock_suspect` | warning | core deferred an event from this node for a timestamp far ahead in the last 15 minutes, and has stored none from it since |
| `server_clock` | warning | core deferred events for a timestamp far ahead from at least 2 nodes (and at least half of the nodes it knows) at once: core's own clock is probably the one that is behind. It has no node; the nodes' `clock_suspect` items stand under it with a count |
| `delivery_backlog` | warning | `node.status.spool_backlog` is 100 or more |
| `push_refused` | warning | the node's latest settings command was rejected, or expired while it has pushes off (last 24 h) |

An issue id is the first 16 hex digits of SHA-256 over node, sensor and cause; it is stable, and not secret.

## Advisories (derived, no event)

Beside the needs-attention list, `GET /api/attention` carries `advisories`: items of the same shape (`id`, `node`, `cause`,
`severity`, fixed `text`, fixed `fix`) that are computed again on each request from stored data and have no raise or
clear time (core keeps one row per node for `events_lost` and `spool_damaged`, and one for `server_storage`), no ignore and no maintenance of their own. The causes are the closed list `ADVISORY_CAUSES`
(`signalweave_events/privacy.py`), kept apart from `ATTENTION_CAUSES` so that the state machine and its time table are not
touched. The text is a sentence with whole numbers filled in; nothing a node wrote reaches it.

| Cause | Severity | When |
|---|---|---|
| `restart_loop` | warning | the node's latest `node.status` says `restarts_recent` is 2 or more (the edge's loop guard, restart_guard.py); not shown for a node that is silent (`node_offline`) or in maintenance, whose last report is not news |
| `baseline_drift` | warning | experimental. Over the last 120 days of real arrivals, the last 14 usable days differ from the weekday medians of the history before them by at least half in both of their weeks, in the same direction, and by at least 20 arrivals; needs 28 earlier usable days and 3 of each weekday. It says the baseline may be out of date, not why. Computed at most every 5 minutes |
| `events_lost` | warning | the node's `events_lost` total rose in the last 7 days, by core's receipt clock. The number is what it rose by; a further loss adds to it and starts the 7 days again. An empty backlog, a restart of the node, its silence or its maintenance does not end it. Operators and admins only |
| `spool_damaged` | warning | the same for `spool_damaged`: a damaged spool was set aside. Operators and admins only |
| `node_storage` | warning | the node's latest `node.status` says `spool_fault` is full or unwritable, or it is damaged and events are held in memory; not shown for a silent node, one in maintenance or while `server_storage` stands. Operators and admins only |
| `server_storage` | error | core failed to store an event or the list for a reason that is the database's (full disk, I/O error, damage; a lock only after 60 s), or the API could not write to it. Has no node. While it stands the list is not updated, so no node is called silent for it. Ends when core stores an event, or writes again and nothing failed for 2 minutes |
| `disk_low` | warning | less than `SW_DISK_WARN_MB` (default 1024) is free on the disk of the SQLite database. Not known for PostgreSQL. Operators and admins only |
| `alert_delivery` | warning | alerts are to be sent to an address (ADR-0028) and the last 3 or more attempts failed; says why in fixed words. Ends with the next message or test that is accepted, or when sending is switched off. Operators and admins only |
| `alert_mail` | warning | alerts are to be sent by mail (ADR-0044) and the last 3 or more attempts failed; says why in fixed words. Ends with the next mail or test that the mail server takes, or when mail is switched off. Operators and admins only |
| `view_blocked` | warning | experimental. The camera's newest `sensor.view` says `blocked`, is under 75 minutes old by its stamp and its receipt, and the camera has no problem of its own, is not off or in maintenance, and its node is not silent. `sensor` names the camera. A viewer is given it only for a camera that shows them a zone |
| `view_moved` | warning | experimental. The same for `moved` and `other_view` |
| `cert_expiring` | warning | the CA, dashboard or broker certificate ends within 30 days or has ended, by the server's clock. Nodes sign in with passwords and have no certificate |

Prometheus (`/metrics`, token) and the Home Assistant states count these and the list in fixed names (docs/DEPLOYMENT.md,
Metrics); the learned RF baseline (`GET /api/rf/baseline`, experimental) is its own answer, not an advisory.

## Zone presets and walk test (derived, no new event, key or cause)

The count check (`/api/countchecks`, ADR-0030) reads the `vision.*` events of one camera and zone or line as well, and stores no event: a person's taps
are not events, and are never exported.

The walk test (`GET/POST /api/walktests`, docs/DEPLOYMENT.md) reads stored `vision.*` events of one camera and counts
them per zone; it adds no event type, no metadata key and no needs-attention cause (when every zone stayed empty it reuses the
`no_data` text; when only some did, a fixed sentence about the zone and the walk). The zone presets are a closed list of names and polygons (`ZONE_PRESETS` in
`signalweave_events/zone_presets.py`, tested in `tests/test_walktest.py`: every name passes the zone-name rule and every
shape the settings-command validator).

## Detection overlay and suggested zones (no new event, key or cause)

The zone editor's overlay and the suggested zones (docs/DEPLOYMENT.md, ADR-0021) add no event type, no metadata key and
no needs-attention cause: stored events still hold no position. The camera adapter writes a sidecar file beside the
preview frame instead; it is not an event and is never sent to core.

## Compatibility rules
1. Adding a type or optional metadata key needs no version bump; changing the envelope does.
2. Each bump ships a `MIGRATIONS` entry (see `0.9 -> 1.0`).
3. Unknown versions are rejected and audited.
4. Upgrade core before edges that send new types: older cores reject them.

## What core overrides
- `retention_category` is capped per type, whatever the sender asks for (a shorter one is kept): `rf.spectrum`, `rf.sweep`,
  `sensor.zones`, `sensor.lines`, `sensor.adapter`, `sensor.option`, `node.status`, `node.software` and
  `presence.enrolled_device`: short; `sensor.health`: long; `audit.privacy_drop`: audit; all others: standard.
- Timestamps more than `SW_MAX_FUTURE_S` (default 1 h) ahead are not stored and **not acknowledged**: the
  edge keeps the event and offers it again, so a wrong clock delays data instead of losing it.
- After a presence withdrawal, older presence events for that ref are refused.
- A node sending faster than `SW_NODE_RATE` is likewise not acknowledged until it slows.
- The dedupe key is (`node_id`, `event_id`), so one node cannot suppress another's events.
- When a node's recent `node.status` reports alternate between `instance` numbers, core writes the audit record
  `node.conflict` (`{"node": ...}`, at most hourly) and `/api/nodes` reports `conflict: true`. Nothing is refused.

## Separation of data stages
One envelope, distinguished by `stage` and retention category. Separate physical tables per stage
are deferred until query patterns require them.

### Clothing estimates (ADR-0052, experimental)

Person detections and zone arrivals/departures may include upper_color and lower_color.
Each uses the existing color vocabulary (white, black, gray, silver, red, orange, yellow,
green, blue, purple, unknown). Unknown includes poor light and small images. Missing keys
mean no estimate, including older producers and withheld views. Line events have no labels.
Use a new server before updating cameras. No envelope change or data migration is required.
