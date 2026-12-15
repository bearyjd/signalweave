# Backlog

## Needs hardware
- [ ] Run benchmarks B1-B10 on the Pi 5 (research/HARDWARE-BENCHMARKS.md). Done 2026-12-14: B1, B2 (fails at 30 MSPS), B3, B9, B8/B10 broker stop and edge kill, partial B4. Left: B5 webcam, B6 detector, B7 GPS, cable pull and power cycle, B4 with camera and GPS.
- [ ] bladeRF delivers 4.00x the requested rate (508 real samples, then 1524 held copies) and USB 3 caps at ~92 MSPS. The
  SDR adapter detects and removes the copies (`rate_corrected`, experimental; checked once on the radio).
- [ ] SDR: the cause of the padded blocks is unknown (libbladeRF 2.5.0 with firmware 2.6.0? FPGA 0.14.0 vs a newer image?).
- [ ] SDR: whether the kept blocks are contiguous in time is untested.
- [ ] SDR: reads through SoapySDR sometimes stall at 5 MSPS, cause unknown. After `Transfer timed out` /
  `wait_for_buffer: Timed out` the stream delivers part of the request (2k to 240k samples) and then nothing on the same
  device handle; closing and reopening recovers, which the adapter does after any failed read. Intermittent (2 of 10
  three-read trials with default settings; four of four after a session at 1 or 10 MSPS in an earlier run). `buflen`,
  `buffers` and `transfers` stream settings changed the sample count, but 1 to 3 of 10 trials failed with each, so none
  is shown to help and nothing was changed. Not tried: a newer libbladeRF or FPGA image, a C client doing the same sequence.
- [x] SDR: `poll` no longer waits for the radio: a SoapySDR source is opened, read and evaluated on a worker thread
  (poll at most 0.4 ms on the Pi, 2026-12-14). A driver call that never returns cannot be interrupted: the sensor turns
  degraded, then failed, and stays so until it returns or the edge is restarted.
- [ ] SDR: a failed read of one band drops the events of the bands measured before it in the same round.
- [ ] SDR: the first heartbeat of a radio now says `ok` before the first measurement has finished.
- [ ] SDR: very quiet input, whose quantised samples repeat by chance, comes out flagged `rate_suspect`.
- [ ] Monitor (QDTECH MPI7002): the Pi detects it at the right mode; the user reported that it needs its own power feed (not measured).
- [ ] gpsd adapter against a real receiver; chrony offset/jitter as clock-quality input.
- [ ] Camera: detector accuracy and false positives on the actual scene; zone and mask setup.
- [ ] bladeRF through SoapySDR: rates, overruns, DC spike, calibration offset.
- [ ] Real udev rules and `devices:` entries; hotplug recovery.
- [ ] Presence against real phones: sleep behaviour and a sensible `away_after_s`.
- [ ] Camera reconnect against a real device that is unplugged and replugged.

## Needs a decision or review
- [x] Licence chosen: AGPL-3.0-or-later (ADR-0006). Still open: name the copyright holder and decide on a contributor policy before accepting outside contributions.
- [ ] Obligations before publishing images: OpenCV/FFmpeg notices and Debian base-image source offers (research/LICENCES.md).
- [ ] Legal review (docs/PRIVACY.md), which gates face/plate recognition research.
- [ ] Whether to run Frigate instead of the built-in camera pipeline.

## Software
- [ ] Run CI (no remote, so the workflow has never run; `scripts/ci_local.sh` runs its steps here).
- [ ] Docker build; arm64 image build (aarch64 wheels exist for every pin, the image has never been built: docs/RELEASING.md).
- [ ] Package hashes, image signing and pinned CI actions: recommended in ADR-0013 (proposed), not implemented.
- [x] Read-only property zones map and adapters list in the dashboard (reported by the nodes; masks never shown).
- [x] Settings pushed from the dashboard (ADR-0010): enable/disable adapters, zone editor on the map. Not yet: zones drawn on the camera preview image; adding adapters or changing sources remotely (kept off on purpose).
- [x] Server/edge split tested as two separate compose projects joined only through the LAN address and a published port (tests/two_host/*.sh: baseline, partition and heal, impaired link, identity and ACL, settings pushes). One machine, not two: this host's rootless networking lets containers on different networks reach each other, so those checks are counted as skips. Still not tested: two physical machines, a real router/NIC/MTU, tc-style loss.
- [ ] Findings from those tests to decide on:
  - [x] Another node's credentials could take over a node's MQTT session by using its client id (T20): fixed with `use_username_as_clientid true`, covered by tests/compose_secure_smoke.sh (fails without it) and the two-host identity test.
  - [x] On a slow link the edge sent one message per round trip (about 1.6 events/s of about 4/s at 600 ms round trip).
    It now publishes a window of events (ADR-0012): 176 to 188 events in 45 s against 69 in the same test.
    The "no gain" first measured came from running a stale `signalweave:local` image.
  - [ ] Two-host scripts run whatever image is tagged `signalweave:local`. Use `tests/two_host_run.sh`, which builds it
    first. The two-host results recorded for `main` on 2026-12-14 (final pass) ran an image built from the pipelining
    branch, so they need repeating for `main` as it was.
  - [x] `flaky-link.sh`, acks-lost phase, failed when its cut fell just after a keepalive ping (2 of 3 runs on
    2026-12-14). Proven with a diagnostic copy that placed the cut at set times after a logged PINGREQ: paho 2.2.0
    pings every 15 s even while publishing (a completed write does not reset its outbound timer), the lost PINGRESP
    ends the connection 15 s after the ping, the edge reconnects about 1 s later, and the new, uncut connection
    delivered 2357 B inside the window (the failed runs: 2357 and 2359 B). The proxy now cuts new connections too.
  - [x] An edge that cannot reach its broker now logs why (name, refused, timeout, certificate not accepted, login refused); refused settings commands are counted and logged at powers of ten and shown in `status()`; the dashboard says a command is unanswered after two minutes.
  - [x] The server sees whether a node takes pushes and how many commands it refused: `node.status` events, `/api/nodes` and the dashboard's Nodes table.
  - [x] `flaky-link.sh`, acks-lost phase: the first cut swallowed nothing and a second attempt was needed (three
    passing runs). The script read the proxy's counters about 2 s after the cut. Measured with a copy logging every
    chunk: the PUBACKs and core's acks (1216 B) arrived 0.25 to 1.31 s after the cut, before that read, and the only
    bytes counted afterwards were one 24 B ping reply. The proxy now records its counters as it makes the cut, the
    phase has one attempt, and it also requires events that core stored for which the edge has no PUBACK. Five runs in
    a row (2026-12-15, one machine) passed: 1240, 1240, 1240, 1240 and 1618 B swallowed, 0 B delivered, 8 events
    without a PUBACK in each. With the cut not made (diagnostic copy) the phase fails: 0 B swallowed, and with the
    older checks only printed, 0 events without a PUBACK (the older "stored but unconfirmed" count was 4, so it
    could not tell). The observer also counts redeliveries itself now: the old difference of two reads once gave -8,
    and a low baseline could have passed the dedup check with no redelivery.
  - [ ] After the link goes silent the edge needs 15 to 30 s to notice, depending on when the next keepalive ping is
    due (seen: about 15, 16, 22 and 23 s); measured, not a defect.
  - [x] Two edges given the same node id: event ids now carry a per-install number, and core flags the node (`node.conflict`, ADR-0016). Detection takes about 15 minutes and refuses nothing; adapters other than `sim-*` choose their own ids.
  - [ ] `node_conflict` and `_note_conflict` in apps/core/signalweave_core/service.py subtract timestamps directly; AGENTS.md says to measure intervals with `seconds_since`.
- [x] Out-of-process plugins (ADR-0011, experimental; unavailable on stock Raspberry Pi OS: its kernel has no Landlock, so plugins refuse to start there): Landlock + seccomp + limits, every event checked. Verified inside the project image under rootless podman (tests/container_plugin_smoke.sh); CPU limit and `plugin.toml` manifest added, and a plugin in the full TLS compose stack passed once (tests/compose_plugin_smoke.sh, amd64). Not yet: Docker, a real third-party plugin, testing on arm64, plugin signing, confining the built-in adapters.
- [ ] Plugins on stock Raspberry Pi OS: a container per plugin is proposed (ADR-0014), not implemented.
- [x] Summary reads only camera health and the rain flag instead of every heartbeat and observation: same answers, about 3.5x faster (synthetic, one host: 35 days 0.98 s to 0.32 s, 365 days 12.7 s to 3.6 s).
- [x] Rollup for long-range queries: rain per 15 minutes, kept in step with deletion by triggers (ADR-0015).
- [x] One-year summary under 1.5 s: 0.75 s (median of 5, 951,920 synthetic events, load about 2, 2026-12-14). Under heavy load (18) it was 1.25 to 1.78 s.
- [ ] Seasonality and weather in baselines.
- [ ] PostgreSQL option.
- [x] Dashboard: a failed sign-out (server error or unreachable) now clears the page and says the session was not ended.
- [ ] Tests: the thresholds of tests/two_host/baseline.sh depend on the simulated time of day (quiet hours give a smaller first burst). Its wait was lengthened; the dependence remains.
