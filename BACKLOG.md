# Backlog

## Needs hardware
- [ ] Run benchmarks B1-B10 on the Pi 5 (research/HARDWARE-BENCHMARKS.md). Done 2026-12-14: B1, B2 (fails at 30 MSPS), B3, B9, B8/B10 broker stop and edge kill, partial B4. Left: B5 webcam, B6 detector, B7 GPS, cable pull and power cycle, B4 with camera and GPS.
- [ ] bladeRF delivers 4.00x the requested rate (508 real samples, then 1524 held copies) and USB 3 caps at ~92 MSPS. The
  SDR adapter detects and removes the copies (`rate_corrected`); left: find the cause (libbladeRF 2.5.0 vs firmware 2.6.0?
  FPGA 0.14.0 vs a newer image?), check whether kept blocks are contiguous, and why 5 MSPS reads time out through SoapySDR.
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
- [ ] Run CI; Docker and arm64 builds; package hashes and image signing.
- [x] Read-only property zones map and adapters list in the dashboard (reported by the nodes; masks never shown).
- [x] Settings pushed from the dashboard (ADR-0010): enable/disable adapters, zone editor on the map. Not yet: zones drawn on the camera preview image; adding adapters or changing sources remotely (kept off on purpose).
- [x] Server/edge split tested as two separate compose projects joined only through the LAN address and a published port (tests/two_host/*.sh: baseline, partition and heal, impaired link, identity and ACL, settings pushes). One machine, not two: this host's rootless networking lets containers on different networks reach each other, so those checks are counted as skips. Still not tested: two physical machines, a real router/NIC/MTU, tc-style loss.
- [ ] Findings from those tests to decide on:
  - [x] Another node's credentials could take over a node's MQTT session by using its client id (T20): fixed with `use_username_as_clientid true`, covered by tests/compose_secure_smoke.sh (fails without it) and the two-host identity test.
  - [ ] On a slow link the edge sends one message per round trip and polls sensors while flushing: at 600 ms round trip it delivered about 1.6 events/s of about 4/s produced, the backlog grew without loss, and polling stalled during long flushes. Pipelining publishes would change delivery (ADR-0002).
  - [x] An edge that cannot reach its broker now logs why (name, refused, timeout, certificate not accepted, login refused); refused settings commands are counted and logged at powers of ten and shown in `status()`; the dashboard says a command is unanswered after two minutes. Still not visible to the server: whether a node has pushes switched off, and the refused count (it is in the node's log, not sent as an event).
  - [ ] After the link goes silent the edge needs about 22 s (1.45 x the 15 s keepalive) to notice; measured, not a defect.
  - [ ] The simulators derive event ids from the node id, so two edges given the same node id collide silently in core.
- [x] Out-of-process plugins (ADR-0011, experimental; unavailable on stock Raspberry Pi OS: its kernel has no Landlock, so plugins refuse to start there): Landlock + seccomp + limits, every event checked. Verified inside the project image under rootless podman (tests/container_plugin_smoke.sh). Not yet: Docker, a plugin in the full compose stack, CPU limit, a real third-party plugin, testing on the Pi's kernel and arm64, plugin manifests and signing, confining the built-in adapters.
- [x] Summary reads only camera health and the rain flag instead of every heartbeat and observation: same answers, about 3.5x faster (synthetic, one host: 35 days 0.98 s to 0.32 s, 365 days 12.7 s to 3.6 s).
- [ ] Rollups for long-range queries: a year still takes about 3.6 s, mostly the rain flag (525k rows). Stored rollups must be deleted with the day they come from (privacy), so they need their own tests. Seasonality and weather in baselines.
- [ ] PostgreSQL option.
