# Roadmap

What SignalWeave needs to become a finished product, in order. Revised 2026-12-23 after a comparison with about 26 other
products. Details and small items are in the [backlog](BACKLOG.md), hardware steps in the
[Pi deployment and reliability plan](docs/PI-OPERATIONS-PLAN.md). An item is not a promise, and has no date.

## The aim
A small site can count activity with **counts it can trust**: every number says whether the sensors were watching. Only
events are kept by default, no video, and everything works on the site's own network.

## Where it stands

| Area | Built and tested in software | Still open |
|---|---|---|
| Edge | Supervisor, spool that survives a full or damaged disk (experimental), acknowledgements, TLS, one command to install, update, check and remove a node ([guide](docs/INSTALL.md)), rehearsed on the Pi with simulated sensors | GPS with a fix, cable pull and power cycle, long runs |
| Camera | Pipeline, masks, zones, tracking, zone editor, walk test, count check (experimental) | Accuracy. One person was counted live, in one trial; the detection rate and false counts are unmeasured |
| Dashboard | Setup checklist, phone layout, event history and export, needs-attention list, saved alerts, sending them to an address on the site's network ([guide](docs/ALERTS.md)) (experimental) | An alert on a real phone through Home Assistant; a real mail server |
| Analytics | Typical hours, anomalies, incomplete periods, weekly totals, rain comparison | Weeks of real data; tested on synthetic data only |
| Server | One-command backup, restore, upgrade and rollback (experimental, SQLite only); separate server and edge; a helper for the start after a reboot and for updates from the dashboard (experimental; tried on real podman in a container, never with a real reboot) | Upgrade with a real edge in the same stack, a host reboot, the helper on a real machine, arm64 |
| Radio | Aggregate spectrum, waterfall (experimental, receive-only) | Calibration; 30 MSPS overflowed in the strict check |

## Next, in order
The order is a judgement: value to the person running a site first, then what others build on.

| # | Item | Today | Done when |
|---|---|---|---|
| 1 | **Alerts outside the dashboard**, on the site's own network | Core sends chosen rules to one HTTP address ([guide](docs/ALERTS.md)), experimental, and mails them through a server on the network (experimental, ADR-0044, tried only with a stand-in). Tried with a real Home Assistant 2026.12.3 and made-up events, up to what it hands to the push service; not tried with a phone | A saved rule reaches a phone through a real Home Assistant, with the dashboard closed; then the mail reaches a mailbox through a real server on the network. See the limits below |
| 2 | **"Was it watching?" with every count** | Built, experimental (ADR-0029): the dashboard, history, exports, reports, timeline, alerts and messages, walk test, radio, presence and unrecognized devices, metrics and Home Assistant say it. Changed detector and radio settings are listed, if the node names them (made-up data only). Missing: a mark on the radio baseline, and changes in alert messages. Tested with made-up data, an earlier state also in a running Home Assistant; not tried with a real camera that failed | Every count, chart, API answer and export says which part of its period was not watched, and when zones or settings changed |
| 3 | **Setup and updates from a phone or browser** | Two commands on the server and a [guide](docs/INSTALL.md), with a checklist in the dashboard. Sensors that were prepared at the install can be chosen in the dashboard, and `pi_deploy.py add` adds a Pi in one command (experimental, ADR-0031, not tried on a Pi). A node can be switched to a version that was brought to it, and back, from the dashboard (experimental, off by default, ADR-0037, tried on one Pi, without a power cut). A helper on the server, off until it is installed, starts it after a reboot and lets an admin switch to a version that was prepared there, go back, and make a backup (experimental, ADR-0043, tried with real podman and systemd in a container: no reboot of a real computer yet). A server from a bundle can be switched there too, to what `prepare --bundle` loaded (experimental, podman simulated in the tests). Bringing a version to the server or a node still needs a terminal | A new site gets to its first real event, and to a new version and back, without a terminal after the first install |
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
5. The possible event loss after an edge restart: not reproduced in 72 restarts of containers, cause unknown. `scripts/pi_reconcile.py restarts` can repeat this on an installed node; not yet run on one.

"Proven" needs a dated entry in [the benchmark log](research/HARDWARE-BENCHMARKS.md): device, firmware, OS, method, result.

## Later, if someone needs it
Decided by the owner on 2026-12-28: not part of finishing this roadmap.

Finding network cameras by themselves (ONVIF; an RTSP address is accepted today, but was never tried with a real camera), AI accelerators, radar or thermal sensors for
places where a camera is not welcome, other languages, seasonal patterns, PostgreSQL beyond experimental.

## Not planned, on purpose
- Face or plate recognition, or following people or vehicles between cameras.
- Video archives, or clips kept by default.
- Decoding radio signals, identifying devices by radio, or transmitting.
- A required vendor account or cloud service.

The rules behind this are in [AGENTS.md](AGENTS.md) and [docs/PRIVACY.md](docs/PRIVACY.md). Isolated lab experiments with
consenting test devices stay separate from the product (ADR-0007).

## Waiting for an owner decision
- Setup and updates from a browser (item 3). The first part, choosing a prepared sensor, is built and off by default (ADR-0031). Open:
  - Whether that part goes in at all: it widens what an admin session can do (ADR-0010). Recommended: yes.
  - Whether item 3 counts as done if the first install, a new Pi and what is written in `edge.toml` still need a terminal. Recommended: yes.
  - Whether the guide recommends `--remote-updates`. Recommended: only after a power cut during a switch on a real Pi. The run with versions that fail on purpose is done ([measured](research/HARDWARE-BENCHMARKS.md)).
  - What the guide recommends to offer. Recommended: GPS and radio; a camera only when it is named, because any admin could then start it. The
    guide says so today; this can be changed.
  - Pairing a new node by a code or an SD card image, which needs a new network address on the server. Recommended: no, keep SSH.
  - Who holds a signing key for releases, where, and how it is replaced. Recommended: the owner, offline; nothing that needs it before it exists.
  - Whether the server fetches new versions from the internet by itself. Recommended: no, upload only.
  - Decided by the owner on 2026-12-28: bringing a new version to the server or a node keeps needing a terminal; nothing is uploaded from the
    browser. Item 3 counts as done except that step.
- What "deleted" means to a person who deletes data, given backups and journals.
- Whether damaged edge spools that were set aside are deleted after a time.
- Count check (ADR-0030), built with these defaults: only admins run one, operators read the results and viewers see nothing of it;
  only the totals are kept, as long as standard data (90 days), never the single taps; a range is given from 10 judged passes on, and
  the guide advises 20; a count may come 5 seconds before to 10 seconds after a tap.
- Reports (item 7). Built with these answers until the owner says otherwise:
  - Who may download one? Every signed-in account, viewers too: the pages already show these totals. Against it: a file cannot be taken back.
  - Is each download put in the audit log? Yes, one record.
  - Is there a row for the whole site beside those for the zones? Yes, first in each period.
  - When does a week begin? On Monday, as on the dashboard.
  - Are days and weeks that are not over in the file? Only if the range names them; the column `ended` then says `no`.
- Whether signed-out people are told of a storage failure, and whether there is a notice page without sign-in.
- Whether feedback on unusual hours is stored, and which clock decides when a gap needs attention.
- Whether display names may be typed freely.

## The comparison
[Traffic Monitor](https://github.com/glossyio/traffic-monitor/releases) (open source, on a Pi) is closest: its 0.8.0 added
phone setup, browser updates and a log of when each sensor was watching. [Agent DVR](https://www.ispyconnect.com/buy?src=occupancy-counter)
sells counting and occupancy, and [Axis](https://help.axis.com/en-us/what-is-new-in-axis-camera-station-pro) is the commercial
benchmark, with alerts for a degraded picture. Those three were checked at the source on 2026-12-22. The evidence of demand is
thin for some items. No evidence was found that buyers look for radio sensing, so it does not lead this list.
