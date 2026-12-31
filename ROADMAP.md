# Roadmap

**[North Star v1.4](docs/NORTH-STAR.md)** governs product priorities and acceptance.
Earlier planning below is historical. Preserve measurements and open hardware checks.

SignalWeave is the independent correlation and visualization layer for finding patterns in
people and selectors, including bounded, inspectable associations between selector
observations and person or vehicle observations. Optional plugins are raw data feeds
maintained separately; this repository works from accepted events. Macro analysts extract meaning over time and space,
while tactical analysts answer questions such as **“Was I followed today?”**. The main
repository analyzes synthetic data and accepted events so censored models can work here;
plugins do the heavy lifting (receivers, decoding and real capture) and are handled by
uncensored models.

## Active milestones

Follow §11 in order. M0 establishes the baseline, M1 delivers offline journey review,
M2 covers concurrent home activity, clothing history, cross-source correlation and analyst
views, M3 integrates Pico summaries, M4 secures evidence, M5 adds Android and M6 verifies
field operation.
[Baseline, operator steps and source mapping](docs/JOURNEY-REPLAY.md) ·
[Run the M0–M6 software checks](docs/TACTICAL-ACCEPTANCE.md)

| Step | Available evidence | Open acceptance work |
|---|---|---|
| M0 | ADR-0052, preflight, source mapping and baseline | Confirm Pico inventory and release checks |
| M1 | [Synthetic GPS replay and gpsd binding](docs/JOURNEY-REPLAY.md), [owner controls, local GPS worker, home zone and manual transfer](docs/PRIVATE-JOURNEYS.md), dashboard_journey.py, [simulated GPS fallback](docs/TACTICAL-ACCEPTANCE.md#gps-fallback-rehearsal) | Automatic private sync, real phone fallback and field validation |
| M2 | test_vision.py, test_event_history.py and test_timeline.py; [synthetic Multi-INT fusion](docs/MULTI-INT-FUSION.md) read model, lab/production artifacts and admin Patterns/Tactical views with synthetic experimental person and vehicle associations, [simulated home baseline with incident exclusions](docs/JOURNEY-REPLAY.md) | Field evaluation, calibration and authorized private baseline integration |
| M3 | test_sdr_summary.py, [eight-hour synthetic replay with per-node summary gaps](docs/TACTICAL-ACCEPTANCE.md#reading-the-m3-radio-report) | Wire the existing approved producer on Pico, benchmark resource limits |
| M4 | [Synthetic metadata retention, stale backup restore, expired replay, holds and tamper drills](docs/TACTICAL-EVIDENCE.md) | Encrypted segment buffer, holds, expiry, recovery |
| M5 | [Synthetic multi-page phone handoff, interrupted sync and out-of-order recovery](docs/TACTICAL-PHONE.md) | Android pairing, UI and device verification |
| M6 | [Synthetic journey scorecard](docs/TACTICAL-ACCEPTANCE.md#reading-the-m6-journey-scorecard), SQLite recovery drills, local mark benchmark and deployment guides | Supervised trials and release sign-off |

## Historical roadmap

What SignalWeave needs to become a finished product, in order. Revised 2026-12-23 after a comparison with about 26 other
products. Details and small items are in the [backlog](BACKLOG.md), hardware steps in the
[Pi deployment and reliability plan](docs/PI-OPERATIONS-PLAN.md). An item is not a promise, and has no date.

## The aim
A small site can count activity with **counts it can trust**: every number says whether the sensors were watching. Only
events are kept by default, no video, and everything works on the site's own network.

## Where it stands

| Area | Built and tested in software | Still open |
|---|---|---|
| Edge | Supervisor, spool that survives a full or damaged disk (experimental), acknowledgements, TLS, one command to install, update, check and remove a node ([guide](docs/INSTALL.md)); ran on a Pi with real sensors, and lost no event over ten restarts and a reboot | GPS with a fix, cable pull and power cycle, an unbroken 72-hour run |
| Camera | Pipeline, masks, zones, lines, tracking, zone editor, walk test, count check (experimental) | Accuracy. One person was counted live, in one trial; the detection rate and false counts are unmeasured |
| Dashboard | Setup checklist, phone layout, event history and export, needs-attention list, saved alerts, sending them to an address on the site's network ([guide](docs/ALERTS.md)) (experimental) | An alert on a real phone through Home Assistant; a real mail server |
| Analytics | Typical hours, anomalies, incomplete periods, weekly totals, rain comparison | Weeks of real data; tested on synthetic data only |
| Server | One-command backup, restore, upgrade and rollback (experimental, SQLite only); separate server and edge; a helper for the start after a reboot and for updates from the dashboard (experimental; tried on real podman in a container, never with a real reboot) | Upgrade with a real edge in the same stack, a host reboot, the helper on a real machine; arm64 is run in CI only |
| Radio | Aggregate spectrum, waterfall (experimental, receive-only) | Calibration; 30 MSPS overflowed in the strict check |

## Next, in order
The order is a judgement: value to the person running a site first, then what others build on.

| # | Item | Today | Done when |
|---|---|---|---|
| 1 | **Alerts outside the dashboard**, on the site's own network | Core sends chosen rules to one HTTP address ([guide](docs/ALERTS.md)), experimental, and mails them through a server on the network (experimental, ADR-0044, tried only with a stand-in). Tried with a real Home Assistant 2026.12.3 and made-up events, up to what it hands to the push service; not tried with a phone | A saved rule reaches a phone through a real Home Assistant, with the dashboard closed; then the mail reaches a mailbox through a real server on the network. See the limits below |
| 2 | **"Was it watching?" with every count** | Built, experimental (ADR-0029): the dashboard, history, exports, reports, timeline, alerts and messages, walk test, radio, presence and unrecognized devices, metrics and Home Assistant say it. Changed detector and radio settings are listed, if the node names them (made-up data only). Missing: a mark on the radio baseline, and changes in alert messages. Tested with made-up data, an earlier state also in a running Home Assistant; not tried with a real camera that failed | Every count, chart, API answer and export says which part of its period was not watched, and when zones or settings changed |
| 3 | **Setup and updates from a phone or browser** | Two commands on the server and a [guide](docs/INSTALL.md), with a checklist in the dashboard. Sensors that were prepared at the install can be chosen in the dashboard, and `pi_deploy.py add` adds a Pi in one command (experimental, ADR-0031, not tried on a Pi). A node can be switched to a version that was brought to it, and back, from the dashboard (experimental, off by default, ADR-0037, tried on one Pi, without a power cut). A helper on the server, off until it is installed, starts it after a reboot and lets an admin switch to a version that was prepared there, go back, and make a backup (experimental, ADR-0043, tried with real podman and systemd in a container: no reboot of a real computer yet). A server from a bundle can be switched there too, to what `prepare --bundle` loaded (experimental, podman simulated in the tests). Bringing a version to the server or a node still needs a terminal | A new site gets to its first real event, and to a new version and back, without a terminal after the first install. Counts as done (decided 2026-12-29), with a terminal for the first install, a new Pi, `edge.toml` and bringing a version |
| 4 | **Count check** | Built, experimental (ADR-0030): an admin taps for each one that enters a zone, or passes a line in or out, and the Overview shows hits, misses and false counts. Tested with made-up data; not tried at a real camera | A person tallies passes by hand, and the dashboard shows hits, misses and false counts for that camera and zone |
| 5 | **Camera view checks**: frozen, blocked or moved | A camera that stops sending pictures is reported. One that repeats the same picture is reported if the check is switched on for it (experimental, off by default, ADR-0032): the time is then not watched. One that is covered, in the dark or was moved gets a note beside its counts and an advisory, if those checks are on (experimental, off by default, ADR-0035); its counts and what is watched stay as they are. Missing: a measurement on a real camera, and only then a mark on the counts themselves | Each fault is reported as a health problem, and the affected counts are marked (item 2). Masks and zones are never changed by themselves |
| 6 | **Line crossing with direction** | Zones, and the way a track moved in the picture (left, right, up, down). People and cars that pass sideways are followed better since ADR-0036 (made-up tracks only), so zone counts can go up where people pass one at a time, and down where several are in view. Since ADR-0038 a node counts at a line, in and out (experimental, made-up tracks only); it is drawn in the dashboard, which shows the passages in tables, by week too, and in the CSV report. A count check can be made of a line. Still to do: a count by hand at a real camera | A line drawn in the editor counts in and out, and turning back on it counts as neither |
| 7 | **Daily and weekly CSV reports** | Built, experimental: a file with one row for the site and each zone, by day or week ([how to read it](docs/OPERATOR-HANDBOOK.md#daily-and-weekly-reports)). Tested with made-up data only | A download with totals per zone and period, the time zone and the coverage (item 2) |
| 8 | **Two-step sign-in and read-only API tokens** | Password and role. Read-only tokens are built, experimental (ADR-0033, [how to](docs/DEPLOYMENT.md#api-tokens-for-your-own-tools-experimental)): tested with made-up data and in a sensor of Home Assistant. A second step (a code from an app, recovery codes, a rule for admins or everyone) is built, experimental, off as delivered (ADR-0034, [how to](docs/DEPLOYMENT.md#a-second-step-at-sign-in-experimental)): not tried with a real phone. One fixed token for the Prometheus metrics, whose use is recorded once a day for each address (experimental) | An admin can require a second step; a token can only read, expires, can be revoked and is audited |
| 9 | **Install without internet** | Built, experimental (ADR-0039, ADR-0040, [how to](docs/INSTALL.md#8-without-internet)): a folder that was collected elsewhere installs, updates and restores a server (amd64) and installs Pis, also with a camera. `tests/offline_smoke.sh` goes the server's whole way with real podman and simulated nodes in a network that leads nowhere, and counts what tries to leave: only a DNS question for the name `mqtt` while the broker is stopped ([T32](docs/THREAT-MODEL.md)). The Pi's side is hardware-dependent; what was measured on a Pi is in [HARDWARE-BENCHMARKS.md](research/HARDWARE-BENCHMARKS.md). Not tried: a real closed network, or a Pi with a server in one. Nothing is signed | One bundle, checked by hash, installs and restores a server and an edge with no connection |
| 10 | **Access per site or zone** | Begun: a viewer can be limited to zones and lines, and then has Overview, Activity, History, the report and, read only, the dashboard's saved alerts of those (experimental) and nothing else (ADR-0041). An admin sets it in the dashboard or with a command on the server. Accounts, roles and passwords are managed in the dashboard too (ADR-0042, experimental). An API token can be limited to zones and lines too (experimental, tested with made-up data). Sent alerts stay site-wide. One server is one site | An account sees only the zones it was given, on every route and in every export |

### Limits for alerts outside the dashboard
Decided by the owner on 2026-12-23: alerts may leave the dashboard. Built, experimental (ADR-0028).
- Off by default. Only an admin turns it on and sets the address, and each change is audited.
- Only addresses on the site's own network. The address is checked at each connection, not only when it is saved, because
  a name can later point elsewhere. Redirects are not followed.
- No cloud service, so no phone push through one. That would be a new decision.
- A message carries no more than a viewer may see: nothing from masked zones, no identifiers and no enrolled devices.
- A receiver that fails or hangs never delays core, and the dashboard shows that delivery fails.
- By mail (ADR-0044) the limit is on the mail server, not on who it mails: any recipient is allowed, also outside the site
  if that server passes mail on (decided by the owner on 2026-12-27).

## Anti-stalking tool suite
Decided by the owner on 2026-12-27 ([what it does and does not](docs/ANTI-STALKING.md), ADR-0045). In this order, one
change each:
1. Name and scope (done with this text).
2. The box knows that it moves (from GPS speed, no position needed) and its radio uses other settings then (built, experimental,
   ADR-0046).
3. Sweep: a signal strength meter per band, to search one's own car and belongings. Experimental, receive-only (built,
   ADR-0047; not tried with a tracker).
4. When unrecognized devices were on a node's network, how many at once, and a map of where the node was (experimental, ADR-0048).
5. A timeline of movement, radio activity, counts and registered devices (built, experimental, ADR-0049; tried with made-up data only).
6. A handover file with checksums and notes in plain words (built, experimental, ADR-0050).

## Alongside: proof on real hardware
Software cannot replace these. Until they are measured, the claims stay `experimental` or `hardware-dependent`.
1. Camera accuracy on a real scene, by day and in poor light, with timed passes (item 4 makes this a dashboard task).
2. A 24-hour and then a 72-hour run on the Pi with camera and radio, with every event reconciled. A 24-hour run and a 72-hour span (not unbroken) with real sensors are recorded, without reconciliation by event. One later window of 24 hours, with 9 node starts in it, was reconciled event by event (`scripts/pi_reconcile.py`, experimental). An unbroken, reconciled 72 hours is still open.
3. A cold boot, cable pull and power cycle of the Pi, and a reboot of the server. A reboot of the Pi and ten restarts of its node lost no event (2026-12-28); the rest needs hands.
4. GPS with a sky view.
5. The possible event loss after an edge restart: not reproduced in 72 restarts of containers, cause unknown. `scripts/pi_reconcile.py restarts` repeats this on an installed node: one run of ten restarts on a Pi lost none (2026-12-28).

"Proven" needs a dated entry in [the benchmark log](research/HARDWARE-BENCHMARKS.md): device, firmware, OS, method, result.

## Later, if someone needs it
Decided by the owner on 2026-12-28: not part of finishing this roadmap.

Finding network cameras by themselves (ONVIF; an RTSP address is accepted today, but was never tried with a real camera), AI accelerators, radar or thermal sensors for
places where a camera is not welcome, other languages, seasonal patterns, PostgreSQL beyond experimental.

## Not planned, on purpose
- Face or plate recognition (coarse appearance labels and selector correlation are planned).
- Video archives, or clips kept by default.
- Decoding radio signals, identifying devices by radio in production profiles, or transmitting.
- A required vendor account or cloud service.

The rules behind this are in [AGENTS.md](AGENTS.md) and [docs/PRIVACY.md](docs/PRIVACY.md). Isolated lab experiments with
consenting test devices stay separate from the product (ADR-0007).

## Decisions of the owner
Nothing on this list waits for a decision. Decided on 2026-12-30: the main repository is synthetic-data analysis and
visualization for censored models; plugin repositories do the heavy lifting and are handled by uncensored models.
SignalWeave is the correlation and visualization tool for patterns in people and selectors; plugins are raw data feeds
maintained separately, and the host supports macro and tactical analysts. Decided on 2026-12-29: the built defaults
and the written recommendations are accepted.
- Setup and updates from a browser (item 3):
  - Choosing a prepared sensor in the dashboard stays (ADR-0031, off by default).
  - Item 3 counts as done although the first install, a new Pi and what is written in `edge.toml` need a terminal. So does
    bringing a new version to the server or a node (decided on 2026-12-28): nothing is uploaded from the browser.
  - The guide recommends `--remote-updates` only after a power cut during a switch was tried on a real Pi. It was not yet.
  - The guide offers GPS and radio, and a camera only when it is named.
  - A new node keeps being installed over SSH: no pairing code and no SD card image.
  - The owner holds any signing key for releases, offline. None exists, and nothing needs one before it does.
  - The server does not fetch new versions from the internet by itself.
- "Deleted" means removed from the live database. Backups, snapshots and remnants on an SSD remain.
- A damaged edge spool that was set aside is deleted after 30 days (built, experimental; ADR-0025, [PRIVACY.md](docs/PRIVACY.md), Limits).
- Count check (ADR-0030) and reports (item 7) stay as built.
- Signed-out people are not told of a storage failure, and there is no notice page without sign-in.
- Feedback on unusual hours is not stored, and the clock that decides when a gap needs attention stays as built.
- Names of nodes, sensors and zones are not typed freely as display names.

## The comparison
[Traffic Monitor](https://github.com/glossyio/traffic-monitor/releases) (open source, on a Pi) is closest: its 0.8.0 added
phone setup, browser updates and a log of when each sensor was watching. [Agent DVR](https://www.ispyconnect.com/buy?src=occupancy-counter)
sells counting and occupancy, and [Axis](https://help.axis.com/en-us/what-is-new-in-axis-camera-station-pro) is the commercial
benchmark, with alerts for a degraded picture. Those three were checked at the source on 2026-12-22. The evidence of demand is
thin for some items. No evidence was found that buyers look for radio sensing, so it does not lead this list.
