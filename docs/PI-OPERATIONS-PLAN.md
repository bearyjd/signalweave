# SignalWeave deployment and reliability plan

**[North Star v1.4](NORTH-STAR.md)** governs product priorities and acceptance.
Earlier planning below is historical. Preserve measurements and open hardware checks.

Agreed 2026-12-21. Starting revision `e209080`. This is the implementation and verification plan.
An unchecked box means evidence is still required. Use [the hardware log](../research/HARDWARE-BENCHMARKS.md)
for measurements and [the operator handbook](OPERATOR-HANDBOOK.md) for operating procedures.

## Decisions and boundaries

- Run automated tests first. Arrange supervised physical tests separately. Keep the existing node running
  throughout development. Use a separate release, service, spool, TLS broker, credentials and storage for trials.
- Start with labelled synthetic sensors. Real inputs require an explicit local choice. No raw radio samples,
  third-party payload decoding, saved camera frames or identifying datasets. Preserve masking, consent,
  withdrawal, deletion, audit and restart protections. Bounded, inspectable selector-to-person or
  selector-to-vehicle associations are allowed under North Star §7 and ADR-0058; they create no persistent
  identity or identity graph.
- Keep alerts in the authenticated dashboard. Provide configurable local rules, quiet hours, grouping,
  cooldowns, clear and maintenance behavior. No cloud delivery. (Since 2026-12-23 delivery on the site's own network is
  approved and built, off by default: [guide](ALERTS.md).) LAN discovery is opt-in and cannot grant trust.
- An administrator provisions each node through an already authenticated SSH connection. Keep the CA key
  and other clients' credentials off the node. Use per-node MQTT TLS accounts, manual broker fallback,
  explicit node replacement and revocation. Remote settings remain opt-in. No anonymous pairing endpoint.
- Updates are explicit. Stage a version, verify it, switch atomically and preserve a rollback path.
  Keep mutable state outside releases. Never silently flash firmware or update OS packages.
- Keep the attention gap clock, synchronous SQLite scrubbing and retention semantics. Keep feedback storage,
  an unauthenticated notice page and new third-party channels outside this work.

## 1. Establish the hardware baseline

- [ ] Reconcile the full endurance run with Pi-side logs. Record each gap, restart, throttle flag, dropped read,
  actual rate, queued event count and final distinct IDs. Distinguish lost monitoring from lost data.
- [ ] Correct the 1 MSPS measurement by shortening transfers. Preserve the 50 ms stall limit and count
  measured loss separately. Rebuild for arm64, repeat 10 minutes and check metadata timestamps independently.
- [ ] Verify the xA9 host image, FX3, libbladeRF, plugin build and the adapter actually used by the service.
  Validate 1, 5, 10, 20 and 30 MSPS. Keep spectrum levels experimental until calibrated with a known input.
- [ ] Test a supervised cold boot after a clean shutdown. Confirm service startup without login, host image
  loading, the node instance, restored spool and the first dashboard report.

## 2. Install and operate a Pi

- [ ] One command from a trusted source tree stages dependencies and a simulated-first configuration,
  probes available hardware without starting collection and sets up a user systemd service. Report missing
  prerequisites, including boot persistence, offline dependencies and device permissions.
- [ ] Verify real TLS delivery from the installed service. Test repeated installs, malformed input, partial
  copies, revoked credentials, duplicate identity, process death, invalid config exit 78 and restart backoff.
- [ ] Test explicit upgrades and rollback on the Pi. Check that credentials, policy, zones, spool, instance
  and audit history survive. Verify the new version before removing any known-good release.
  Done so far: install, update, rollback, sensor changes, a new password and removal on one Pi (2026-12-23), a restart (2026-12-24) and
  the server (2026-12-22, amd64), and ten restarts of the node and a reboot with every event accounted for (2026-12-28).
  Open: a power cut, a fresh SD card and the failure cases above in full.

## 3. Validate real sensing

- [ ] Offer a guided, receive-only SDR check with explicit rate, overflow, padding, missing samples and
  calibration status. Refuse an incompatible combination before suggesting activation.
- [ ] Detect local gpsd, report no-fix, PPS and clock quality without printing coordinates. Measure time to
  fix and 24-hour offset and jitter only with sky view and a working reference.
- [ ] Check camera movement using transient masked scene information only. Flag uncertain or low-texture
  input. Require an operator to verify or recalibrate zones. Test illumination changes, occlusion, camera
  displacement, false alarms and recovery. Never silently alter masks or approved zones.
- [ ] Run camera, GPS and SDR together. Record poll latency, queue losses, health, temperature and memory.
  For supervised accuracy tests compare timestamped, anonymous staged crossings against detections and
  report counts, precision, recall and missing coverage. Do not infer accuracy from throughput.

## 4. Storage and performance

- [ ] Compare partial deletion, summary and progress against identical seeded snapshots. Include read
  and writer costs, sparse and dense ranges, mixed sources, timezone boundaries and storage growth.
  Verify byte-equivalent analytics, exact survivors, rollback, concurrent writers, rollups and audit chains.
  Partial deletes and sweeps done 2026-12-22 (`scripts/bench_delete.py`, `tests/test_perf_partial_delete.py`): same
  results, about a quarter less CPU, no gain claimed in wall time. Open: summary and progress, cold HTTP calls, an idle host.
- [x] Provide offline local backup, verification and restore to a fresh location. Check integrity, audit
  continuity, rollups, access modes, corruption, insufficient disk space and interrupted restore. Prevent
  accidental replacement of live data. Document retention and consent reconciliation before reactivation.
  Done 2026-12-22 for core and accounts (`scripts/core_snapshot.py`, `tests/test_core_snapshot.py`; steps in
  [Pi operations](PI-OPERATIONS.md#back-up-and-restore-the-sqlite-core)), on a workstation. Too little space is tested
  with a page limit, not on a full file system. Not rehearsed on a Pi. 2026-12-22: on a server in containers
  `scripts/server_upkeep.py` does this in one command, with secrets and settings (experimental, rootless podman on amd64).
- [ ] Exercise network loss, broker restarts, edge death, full disk and database recovery on disposable
  fixtures. Never fill the actual system disk or damage a live database.
  Done 2026-12-22 at process level (`scripts/recovery_drills.py`): edge death, a full core database, a full disk under
  core (file size limit), the files of a killed core, a damaged index and table, restore and redelivery. Repeated edge
  restarts with every event reconciled by id: `tests/two_host/edge_restart.sh`. The edge's own full,
  unwritable and damaged spool are covered too (2026-12-22): it keeps running and delivers every event it can still read;
  events in a damaged spool stay in the file that is kept. Open: network loss and broker restarts were not part of these
  drills, and nothing was run on a full file system, in containers or on a Pi.

## 5. Fleet operations

- [x] Build local dashboard alerts on the existing cause list. Verify thresholds, deduplication, quiet
  hours across midnight, maintenance, clock changes, recovery, role boundaries and sign-out cleanup.
  Done 2026-12-22 (ADR-0027, experimental): saved rules for system problems and activity, cooldown, quiet hours,
  banners on every view and a history computed from stored data. Works only while a signed-in dashboard is open. Past
  system problems reach back as far as healthy reports are kept. Not measured on the Pi, not run on PostgreSQL.
- [ ] Test admin provisioning, opt-in LAN discovery and manual addressing. Reject untrusted services and
  malformed records. No implicit trust in an advertised name or fingerprint. Show per-node health,
  source, stale state and per-node results without exposing secrets or identifiers.
- [ ] Verify native arm64 execution separately from the CI image build. Keep container support experimental
  until the image has run on target hardware. Record missing engine or kernel capabilities.

## 6. Release gates and longer runs

- [ ] Run focused adversarial tests, lint, Node syntax, full SQLite and experimental PostgreSQL suites,
  browser read/write smoke and the affected stack, two-host or plugin tests from AGENTS.md. Keep tests
  isolated and repeat on the final tree. Preserve failures and skipped checks with reasons.
- [ ] Only after a clean short rehearsal, run a supervised-by-software 24-hour trial then a 72-hour trial
  serially. Use thermal limits, bounded disk use, periodic checkpoints and a final distinct-ID reconciliation.
  Stop on new throttling, unmonitored thermal state, storage danger or data loss. Do not count an interrupted
  run as a pass. Record actual hours and each outage separately.
- [ ] Commit changes in reviewable groups. Ask the owner before each push with branch and commit count.
  Merge only the reviewed commit after green GitHub CI. Verify the resulting main workflow. Record remaining
  limitations and rollback instructions. Do not promote hardware claims without recorded measurements.
