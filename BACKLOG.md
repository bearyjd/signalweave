# Backlog

## Needs hardware
- [ ] Run benchmarks B1-B10 on the Pi 5 (research/HARDWARE-BENCHMARKS.md).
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
- [ ] Zones drawn on the camera preview image; enabling/disabling adapters from the dashboard (needs a decision: the server would push configuration to the node).
- [ ] Test the server/edge split across two physical hosts.
- [ ] Zone editor in the dashboard.
- [ ] Out-of-process plugins with permissions (threat T6).
- [ ] Pre-aggregated rollups for long-range queries; seasonality and weather in baselines.
- [ ] PostgreSQL option.
