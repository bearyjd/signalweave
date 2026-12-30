# SignalWeave | North Star and Codex execution prompt

**Version 1.4 · 30 December 2026 · Authoritative project direction**
**Repository** [bearyjd/signalweave](https://github.com/bearyjd/signalweave) · **License** AGPL-3.0-or-later

## Owner change log

- **27 December 2026 · v1.0** Original mandate.
- **29 December 2026 · v1.1** Owner approved [ADR-0052](ARCHITECTURE.md#adr-0052) to make
  unwanted accompaniment review a primary objective. Recurrence across stops matters even
  when offline. Record repeated observations of authorized enrolled equipment and separate
  tracker reports with their provenance. Keep unknown devices anonymous. Continuous clothing
  analysis supports retrospective review. Owners can configure recording, evidence retention
  and their own journey history. Authorized RF transmission requires a separate admin control.
  These are product requirements. See the [roadmap](../ROADMAP.md) for delivery status.
- **29 December 2026 · Assignment update.** The owner maintains optional plugins
  separately. The agent owns correlation and visualization of accepted observations.
  This assignment supersedes the broader agent mandate below. Product milestones and
  previous measurements remain recorded. See [ownership and integration](CORRELATION-BOUNDARY.md).
- **30 December 2026 · v1.2** Owner clarified that SignalWeave is a **correlation and
  visualization tool for finding patterns in people and selectors**, not another
  acquisition stack. Optional plugins are raw data feeds maintained separately on
  `git.grepon.cc`; the correlation and visualization layer in this GitHub repository works
  independently from accepted events. The product serves two analyst styles: **macro**
  review to find patterns and extract meaning over time and space, and **tactical** review
  to answer a narrow question such as **“Was I followed today?”**. The host stitches
  accepted observations into inspectable “seen again” patterns across time, distance and
  direction, including different GPS coordinates, without claiming identity. The separate
  video/appearance workflow is one such raw-feed plugin; the host correlates all accepted
  feeds. See [ADR-0055](ARCHITECTURE.md#adr-0055) and
  [ownership and integration](CORRELATION-BOUNDARY.md).
- **30 December 2026 · v1.3** Owner set the repository and model working split. The
  visualization and correlation layer in this GitHub main repository is developed, tested
  and demonstrated on accepted events and **synthetic data**, so censored models can work
  here without raw captures, hardware or sensitive identifiers. Optional plugin
  repositories do the **heavy lifting** — receivers, hardware I/O, decoding, capture parsing
  and real-world feed handling — and are maintained separately by uncensored models.
  Plugins release independently and feed accepted events to the host; only the event
  contract crosses between the repositories. See [ADR-0056](ARCHITECTURE.md#adr-0056) and
  [ownership and integration](CORRELATION-BOUNDARY.md).
- **30 December 2026 · v1.4** Owner asked for a host **correlation engine** that can
  associate a coarse appearance (for example, a person in a blue shirt) with the same MAC
  and the same IMSI seen in time and space (and for a vehicle with its selector
  observations), and assign an inspectable **probability that the observations refer to
  the same person or vehicle**. The probability must start from a declared
  low prior, improve as independent consistent observations accumulate over time, and
  fall when evidence conflicts. It is an experimental bounded association estimate, not
  proof of identity, a persistent person ID, an identity graph or a stalking probability.
  Appearance, selector and association records stay separate; every association cites its
  sources, uncertainty, coverage gaps and alternative explanations. Lab identifier events
  can support a MAC+IMSI association; production profiles without selectors report that
  selector evidence is unavailable unless an approved minimized projection exists. See
  [§7 Same-person and same-vehicle association](#same-person-association-experimental) and
  [ADR-0058](ARCHITECTURE.md#adr-0058).

## 1. Mandate to Codex

Act as the lead engineer responsible for shipping SignalWeave. This document supersedes all previous SignalWeave prompts, chat guidance, product plans, architecture proposals, backlog priorities and roadmap assumptions wherever they conflict. It is self-contained. No prior chat is required. Apply subsequent explicit owner amendments in a dated change log. Preserve applicable platform instructions, repository safety rules, historical measurements, licenses and user work.

Install this document as `docs/NORTH-STAR.md` in the target checkout. Link it prominently from README, ROADMAP and the repository agent instructions. Mark superseded planning documents as historical and reconcile contradictory tasks without deleting history. Record consequential design changes in `docs/ARCHITECTURE.md`. If a conflict needs approval under repository rules, document the exact conflict and keep working on independent tasks.

**Build and test the system.** Start with a brief repository assessment, then complete a working end-to-end increment in the same run. Proceed through the ordered milestones as far as the environment permits. Never stop at a design memo, empty services or mock screens. Preserve working deployments and uncommitted changes. Use the existing development workflow. Do not deploy to live systems, activate recording, change radio firmware, send real notifications or publish private data as part of development.

## 2. What the owner needs to know

SignalWeave is a local-first **correlation and visualization tool for finding patterns in people and selectors**. A *person observation* is what a camera or reviewer records, such as a coarse clothing label, zone, direction and dwell. A *selector* is an observable key used to match observations, such as an appearance episode, an enrolled equipment reference, or a lab identifier. Optional plugins are the raw data feeds: they are maintained separately, release on their own schedule, and may live in other repositories. The correlation and visualization layer in this GitHub repository consumes their accepted events and works independently of plugin code, receivers and the network.

The product answers two analyst styles:

- **Macro analysts** review histories across days, sites and journeys to find patterns and extract meaning: recurrence, rhythms, co-occurrence, stops, coverage gaps and changes over time. They need filtering, grouping, comparison, exports and visible uncertainty.
- **Tactical analysts** need a quick, private answer to a narrow question such as **“Was I followed today?”**. They review one journey or recent period with cited observations, gaps, plausible alternatives and a plain-language limit. A tactical review preserves evidence for later macro analysis without claiming more than the observations establish.

For home and travel, answer four questions with a timeline and inspectable evidence.

1. What happened at my property or during this journey?
2. Which people, appearances or selectors recur — and how far apart in time, distance and direction — given the time, environment and coverage?
3. Is there credible reason to review possible unwanted accompaniment or escalating behavior?
4. What did the sensors actually establish, what did they miss, and what can I preserve?

The host stitches accepted observations into explainable **“seen again”** patterns: the same appearance or selector observed over time, distance and direction, including different GPS coordinates. It may say that a person in blue clothing was seen at two stops or that a lab identifier recurred at two nodes. It must not claim those observations are the same individual unless the source actually establishes it. The host may also present a bounded, experimental **same-person or same-vehicle association probability** connecting an appearance cohort (such as blue upper clothing) with a selector bundle such as the same MAC and the same IMSI observed in the same time and space window, or a vehicle observation with its selector observations. The probability is an inspectable estimate, not an identity claim: it starts from a declared low prior, rises with independent consistent visits, falls on contradiction, does not increase from copied reports or missing coverage, stays below certainty, and carries its evidence, uncertainty and alternatives. Appearance and selector records remain distinct and retain their lineage. In production profiles raw selectors are dropped, so identifier recurrence and MAC+IMSI association are lab or approved-projection features; without selectors the host says selector evidence is unavailable. A successful review might say **“Two separate concerns were recorded during this journey. You marked an incident at 14:06. Your phone reported an unwanted tracker at 14:21. GPS coverage was intermittent for six minutes. The same clothing description was recorded at the 14:06 stop and again 2.4 km away at 15:10. Review both events.”** Never give an all-clear when sensors are absent and never claim someone was followed. Do not assign anyone a stalking probability.

### Repository and model split

Manage the two repositories independently around the accepted-event contract:

| Repository | Owns | Works on synthetic data? | Typical model |
|---|---|---|---|
| **SignalWeave main** (GitHub) | Correlation, visualization, analyst views, event contract, SDK and host tests | **Yes — the default working mode** | **Censored models** should be able to change and verify analysis and visuals using accepted events and synthetic fixtures alone |
| **Plugin repositories** (`git.grepon.cc`) | Raw feeds, receivers, hardware I/O, decoding, capture parsing, plugin packaging and releases | Synthetic fixtures for tests; real capture, hardware and raw-feed handling are the heavy lifting | **Uncensored models** handle the heavy lifting and hardware-facing work |

Keep the main repository friendly to censored models: analysis routes, demos and regression tests must run from synthetic data and accepted events without checking out a plugin repository, opening a receiver, possessing hardware or needing real identifiers. Synthetic fixtures keep `provenance.synthetic = true`. Plugins own real capture and feed only schema-valid accepted events across the boundary; a missing or updated plugin never stops the visualization layer.

## 3. Start with the running project

Inspect the current branch, working tree, AGENTS.md, README, ROADMAP, deployment manifests, migrations, tests, SDK, event schema, privacy policy, Pi operations and hardware benchmarks. Record the baseline commit and test results. Trace one real code path from adapter through policy, spool, transport, validation, storage and API to dashboard. Identify where mobile processing belongs before adding dependencies.

The December 2026 baseline is a starting point to verify against the checkout.

- The Python project already has a SensorAdapter SDK, event schema, allowlists, MQTT transport, offline spool, acknowledgements, retention, audit, local authentication, analytics, simulator and dashboard. Reuse them. Preserve SQLite support and current PostgreSQL compatibility. Keep working Docker and rootless Podman paths.
- The repository reports a Pi 5 trial with a USB webcam, local gpsd and a receive-only bladeRF 2.0 micro xA9. A matched radio software stack improved short sample checks. Cold-start verification and calibration remained open. The documented GPS trial had no fix. Synthetic analytics results and emulated builds do not establish field readiness.
- Pico is the owner's existing running SDR host. Treat Pico as a logical node name. Do not assume it is an RP2040, a specific Pi model, or the exact benchmark host. Verify available inventory, host architecture, OS, storage, device access, current capture owner, software versions, clock sources, GPS, camera paths and power limits. Record unknowns. Provide an operator-run, read-only preflight if unavailable.
- Maintain a capability matrix using the repository labels `proven`, `hardware-dependent`, `experimental` and `unsupported`. Only promote hardware claims with measurements in `research/HARDWARE-BENCHMARKS.md`. Distinguish tested software, replay, emulation and physical trials.

## 4. Deployment and data flow

| Component | Responsibility | When disconnected |
|---|---|---|
| Pico | Existing SDR feed, GPS, optional cameras and motion sensors, local mode inference, incident rules, buffer and spool | Continues local processing and marking, shows storage and sensor health |
| Fixed residential nodes | Cameras, contacts, motion, tamper events and local zone rules | Continue monitoring while Pico travels |
| Android companion | Journey controls, own-location fallback, incident button, user-approved safety reports, discreet alerts | Keeps local marks with original timestamps and pending status |
| Atlas | Proposed home core, authenticated review, long-term aggregates, selected incident archive and optional Home Assistant bridge | Other nodes operate without it |
| Tower | Optional local analysis of approved incident material | No real-time dependency |

Maintain separate acquisition and analysis boundaries. Use existing edge and server stacks. Optional raw-feed plugins run at the acquisition edge, do the heavy lifting and are maintained separately by uncensored models; the host correlates only their accepted events and its analysis work stays synthetic-data friendly for censored models, so an unavailable or updated plugin never stops the visualization layer. Add a lightweight local evaluator on Pico sharing deterministic rule code with the core. Avoid a container per function unless isolation or measurements justify it. Use one hardware owner per device. Consume existing outputs through adapters. Never start a second SDR stream against an active receiver.

Process observations through validation and minimization **before** durable buffering. Persist accepted events once locally, evaluate locally, then forward via the existing acknowledged transport. Use durable idempotent writes and replay-safe notification keys. Independently transfer selected evidence using authenticated resumable transfers and checksum verification. Do not send media through routine MQTT topics. A VPN such as Tailscale is optional. Keep application authentication and node permissions.

A home installation and a traveling Pico can operate concurrently. Scope state, rules and baselines to the relevant deployment, node and journey. Pico leaving home must never switch off residential protection.

## 5. GPS-driven residential and mobile operation

Implement a deterministic state machine with an injected clock and replayable inputs. Separate three dimensions.

- **Operating context** — fixed residential, portable stationary, pedestrian, vehicular, stopped during journey, parked or unknown.
- **Health** — connectivity, GPS quality, clock confidence, camera coverage, receiver status, battery and storage.
- **Actions** — incident preservation, manual override and docked synchronization. Any can coexist with an operating context.

Use owner GPS from gpsd as the primary mobile input. Normalize UTC, fix validity, accuracy, velocity, heading, age and source. Accept Android fallback only when explicitly paired and enabled. Handle contradictory sources without switching repeatedly. When deriving speed from positions, require displacement beyond uncertainty and adequate sampling. Use monotonic time for elapsed decisions, UTC for review. Never infer a journey from radio activity.

Start with these configurable simulation settings. Document and tune them with measured trials.

| Condition | Initial decision |
|---|---|
| Fixed node | Stay residential irrespective of GPS drift |
| Portable node with recent fixes, horizontal uncertainty at most 30 m and sustained movement over 0.8 m/s for 30 s | Open one journey if none is active. Require meaningful displacement beyond the error bounds |
| Sustained movement below 6 m/s | Pedestrian candidate, allow an ambiguous travel state for cycling or slow traffic |
| Speed at least 6 m/s for 20 s | Vehicular candidate, without asserting the user is driving |
| Speed below 0.5 m/s for 90 s | Stopped within the same journey |
| Sustained stop for 10 min | Offer parked or journey completion. Incorporate ignition or explicit confirmation when available |
| Fix stale over 15 s, missing or implausible | Show degraded coverage, suspend location-based conclusions and preserve the active session |
| Confirmed return to configured home zone and sustained stop | Resume home profile on portable node after journey closure |

Specify entry and exit hysteresis, minimum dwell, priority of manual override and its expiry. Support journey start, pause, resume and end without GPS. A pause must have visible recording semantics. Persist transitions atomically and recover after restart. Prevent duplicate journeys across tunnels, traffic lights, phone handoffs, clock jumps and brief power loss. Compute geofence membership locally. Avoid retaining precise routes by default.

## 6. Existing sensor inputs and contracts

Inventory actual sources first. Produce a mapping table for each feed with transport, sample shape, units, clock, quality, privacy class, mapping, validity rules, retention and failure behavior. Support existing live adapters, a bounded JSONL import and deterministic historical replay. Never require recollection when an eligible observation already exists. For missing feeds, ship synthetic fixtures and a documented adapter interface.

| Incoming observation | Analysis permitted |
|---|---|
| Owner GPS and inertial observations | Mode, own journey duration, approximate displacement, stops, uncertainty and coverage |
| Existing camera events | Zone activity, direction, dwell, repeated episodes and human review |
| Door, gate, vibration, motion, radar and equipment health | Confirm activity, coverage or tamper events |
| Existing SDR summaries | Band power, noise floor, occupancy, spectrum quality and receiver health |
| Phone unwanted-tracker warning | Preserve whether the source reported a nearby scan result or travel over time, with explicit user import if needed |
| User incident mark or external safety report | Timeline, evidence window, source reliability and review |
| Consented enrolled equipment | Revocable enrollment references for presence and recurrence during authorized enrollment only |
| Other previously collected identifiers | Require an upstream minimized event or aggregate. Reject raw third-party identifiers and stable substitutes before storage |

Preserve repository invariants at both edge and core. No production collection, decoding, retention or correlation of IMSI, IMEI, MAC, BSSID, BLE addresses, TPMS IDs, plates, faces or equivalent persistent third-party tokens. No persistent identity graphs, biometric search, cross-location re-identification outside a bounded review window or unknown-device-to-person or unknown-device-to-vehicle attribution beyond the experimental same-person or same-vehicle association probability in [§7](#same-person-association-experimental). Lab identifier events may support that bounded MAC+IMSI association; production profiles retain no raw selectors unless an approved minimized projection exists. Hashing a persistent identifier does not remove this restriction. Do not import a legacy identity database. For mixed feeds request a safe source projection. Reject noncompliant records without logging their contents. Report accepted, duplicate, expired and rejected counts by bounded reason code.

Use `signalweave_sdk.SensorAdapter` with nonblocking polling, bounded queues and isolated failures. Reuse `gps.fix`, `rf.band_power`, `rf.spectrum`, `contact.state`, `sensor.health`, existing vision events and consent withdrawal semantics. Inspect actual schema before coding. Current GPS fields may need explicit allowlisted extensions for accuracy and speed. Do not assume they exist.

Propose and register only necessary additions, such as `mobility.transition`, `journey.started`, `journey.ended`, `safety.tracker_alert`, `incident.marked`, `incident.review_requested` and `evidence.status`. Use schema-generated valid fixtures. Keep journey and incident relationships in controlled internal tables. Never overload a camera track ID or enrollment reference.

- Preserve event ID, source node and sensor, RFC 3339 UTC with Z, uncertainty, quality flags, confidence, stage, provenance, privacy class and retention category. Set synthetic provenance on every fixture. Keep synthetic and live outputs separated.
- Update shared policy, edge and core checks, `docs/EVENT-SCHEMA.md`, dashboard names and compatibility tests together. Version and migrate envelope changes. Keep metadata closed and typed. Store private notes separately under access controls.
- Handle out-of-order observations using event time with bounded lateness. Mark historical imports as replay. Recompute affected summaries without reissuing live alarms. Preserve source lineage so copies of one report cannot corroborate each other.
- Add dry-run import, atomic checkpoints, idempotent retry, maximum input sizes and a safe error summary. Include tests showing rejected content never reaches logs, metrics, dead letters, exports, caches or the spool.

## 7. Analysis and decision rules

### Residential

Use configured property zones, masked areas, local time, day of week, weather when available and actual sensor uptime. Measure arrivals, departures, dwell, repeat passes, extended stops, approaches, contact changes and camera obstruction. Combine adjacent frames into one episode. Distinguish a single long visit from separate visits. Keep each source episode separate, and let the host correlate episodes by time, place, direction, distance and coarse appearance only as inspectable “seen again” observations. Never turn them into a persistent identity track or claim that separate episodes are the same person; only the bounded experimental same-person or same-vehicle association in the correlation rules may state a probability rather than an identity claim.

Whenever person detection runs, always classify coarse upper and lower clothing colors on
eligible masked frames, including outside incidents. Keep labels with the event for its retention
period and support historical filtering and episode counts by color, zone and time. Respect
withdrawal, deletion and access scope. Do not retain crops for classification. Show side-by-side redacted thumbnails, time, direction, zone, dwell and uncertainty. Three distinct episodes may be described as “Three visits involving blue clothing.” Do not label them the same person; only a bounded same-person or same-vehicle association probability may express that estimate. Include unknown color for poor light. Do not persist appearance vectors or rare combinations of attributes. If safe masking is unavailable, use event descriptions only.

Reuse the existing hour-of-week baseline. Start with a configurable 30-day window, show sample count and covered minutes, and flag insufficient history. Exclude outages, replay duplicates and incident periods from baseline learning. Compare rates per covered hour. Avoid learning repeated concerning activity as normal without review. Display observed values, reference ranges and changes in duration or proximity.

### Mobile and possible unwanted accompaniment

Analyze the **owner's journey** and eligible safety observations over time and space. Segment into movement and stop episodes. Use trustworthy own-location fixes to explain whether user-marked concerns occurred at distinct stops or on a single uninterrupted segment. Keep the minimum derived context needed. Do not reconstruct anyone else's route.

For enrolled equipment such as an owner-approved BLE tag, count separate presence episodes
using the existing enrollment reference. Collapse repeated samples within one episode.
Show the observations alongside journey segments, marks, coverage gaps and independent
tracker reports. Withdrawal removes linked history and derived counts. Neither a recurring
enrollment nor a matching color establishes who was present. Never store unknown BLE addresses
or their hashes. Keep separate reports distinct even when they arrive together.

Implement these initial, testable decisions.

1. A manual mark always preserves available evidence immediately. A single mark does not assert accompaniment.
2. A supported phone alert explicitly reporting an unknown tracker moving with the user warrants immediate private review, even if GPS is unavailable. Preserve the source's wording category. A nearby-only scan stays informational.
3. Two separately initiated user concerns in different journey segments can prompt one combined review. If reliable location is absent, describe only their time separation. Show the original observations and whether they came from one reporter.
4. A separately sourced relevant safety alert can add context to a marked incident. Require independent provenance before describing corroboration. Co-occurrence cannot establish a common actor or intent.
5. Shared roads, transit, crowds, routine deliveries, common clothing, RF fluctuations and repeated camera frames alone never trigger a following warning. Allow optional user-selected environmental context without cloud mapping.
6. Explicit distress actions or a configured urgent property event bypass routine batching. Never recommend confrontation or driving maneuvers. Never automatically call authorities or message contacts.

Represent urgency, observation quality and coverage separately. Use routine, review, elevated and urgent as action labels. Each decision records its rule version, cited source events, supporting facts, alternative explanations, missing coverage and reason for any suppression. Deduplicate per incident, allow escalation through a cooldown, and provide dismiss, annotate, preserve and export actions. Do not let a generative model decide urgency. Explain plainly that someone following without observable safety events may go undetected.

### Correlation, patterns and analyst views

The host correlates accepted observations from all raw-feed plugins and built-in adapters into inspectable patterns. It does not call plugin code, open receivers or require a plugin to be online. Present people and selectors side by side, with their sources clearly distinguished:

- **Time** — when an appearance, selector, enrolled reference or event recurred, with coverage and gaps.
- **Distance** — separation between locations where an observation was recorded, using node GPS, owner GPS or fixed node coordinates when available. Do not invent precision, a route or a location for an unregistered person.
- **Direction** — bearing or travel direction between observations when the sources establish it; say plainly when they do not.
- **Place and context** — home, journey stops, zones, shared roads, crowds and ordinary alternative explanations.
- **Source lineage** — copies of one report cannot corroborate each other, and derived views remain subject to source expiry, withdrawal and access scope.

Provide two complementary workspaces over the same accepted data. A **macro review** aggregates across longer periods and sites, supports filtering, grouping, comparison and export, and shows rates per covered hour and changes in coverage. A **tactical review** focuses on one journey, day or recent window and answers **“Was I followed today?”** with cited observations, missing coverage, uncertainty and alternative explanations. Neither view may present an appearance match as an identity match, build a hidden identity graph, or claim an identifier match in a production profile that retains no raw selectors. The bounded same-person or same-vehicle association probability below may be shown with its evidence and uncertainty. Allow the analyst to move between a tactical finding and the longer history that gives it meaning.

<a id="same-person-association-experimental"></a>
### Same-person and same-vehicle association (experimental)

The host may run a deterministic correlation engine over accepted events and maintain
bounded hypotheses connecting one coarse appearance cohort (for example blue upper
clothing; additional attributes such as gender only when an accepted closed-list event
field exists) with one selector bundle containing the same MAC and the same IMSI seen in
time and space, or connecting a vehicle observation with its selector observations. Keep
the original appearance, vehicle, enrollment and selector observations intact and
separate; an association references them and carries source lineage. See
[ADR-0058](ARCHITECTURE.md#adr-0058) for the owner-approved governance exception.

- **Gating** — group MAC and IMSI observations into one selector bundle when they occur
  together within a short time tolerance at the same node or within a small location
  tolerance. Link bundles to matching appearance episodes by time and place using node,
  zone or valid GPS fixes and their ages. Mark missing GPS, missing direction, ambiguous
  same-zone visits and MAC-only or IMSI-only bundles; do not invent location or direction.
  Require both the MAC and the IMSI for strong evidence.
- **Evidence and probability** — start from an explicit low prior and update log-odds
  sequentially. Each distinct, independent visit contributes evidence from time
  proximity, spatial separation, appearance agreement, selector completeness, source
  independence and coverage. Copied reports, repeat frames and multiple samples from one
  visit count once. Consistent independent visits raise the same-person or same-vehicle
  probability over time; contradictory evidence (such as a distant simultaneous sighting or a clear
  appearance mismatch) lowers it; missing coverage or location leaves it uncertain and
  widens the stated interval rather than raising it. Cap the probability below certainty
  and show its history, each evidence contribution, sensitivity to the prior or weights,
  gaps and ordinary alternative explanations. Calibrate or test the update on synthetic
  fixtures; do not claim real-world accuracy without measurement.
- **Bounds** — the association is scoped to a review window, never assigns a permanent
  person ID or merges observations transitively into an identity graph, and never states
  that a MAC+IMSI bundle proves a person's or vehicle's identity or that anyone followed the owner.
  Keep it distinct from any stalking probability. In a production profile with no
  selectors, report that selector evidence is unavailable; a minimized projection must be
  approved and documented before production uses selector association.

## 8. Pico and the SDR

Treat the full SDR already running on Pico as an existing service to integrate. Prefer its approved summary feed. If only hardware is available, design a receive-only adapter behind the existing SDK and test with synthetic spectrum records first. Keep the capture service receive-only. Exclude third-party payload decoding and raw IQ retention.

For authorized applications only, plan a separate administrator-controlled transmit mode.
Default off at installation and restart. Require explicit arming, exclusive device ownership,
a verified hardware profile with authorized frequency and power limits, visible active state,
auditing, timeout and emergency stop. Refuse activation if any prerequisite is missing.
Development and CI exercise simulations only. Never interrupt Pico's existing capture. Keep the known working driver, firmware and FPGA combination intact.

- Record safe diagnostic details including sample continuity, overflow, repeated blocks, clipping, gain configuration, temperature where exposed, USB contention and processing backlog.
- Separate relative power from calibrated dBm. Never put uncalibrated values into calibrated fields. Extend the schema with appropriate units or withhold the measurement. Compare only compatible receiver profiles.
- Keep local aggregate waterfall previews and bounded incident snapshots. Downsample before transport. Separate home and mobile statistics. Moving between radio environments is routine.
- Treat suspect samples and poor GNSS quality as diagnostics. Do not infer jamming, a transmitter's identity, a follower or intent from these signals.
- Measure cold boot, warm restart, reference accuracy, sustained capture, GPS acquisition and simultaneous camera load. Under load reduce spectrum preview detail and optional inference before jeopardizing incident writes. Report lost intervals explicitly.

## 9. Evidence, privacy and recovery

Provide a single incident action from Pico hardware where available, the dashboard and Android. Use one incident ID across sources. Open the incident immediately and display collecting, partial, ready, failed or expired status per source. A delayed phone mark must show footage already overwritten. Never silently substitute newer material.

Start with a five-minute rolling prebuffer and ten minutes after a mark where recording is enabled and permitted. Use encrypted local segments, bounded storage and atomic reference counting for overlapping incidents. Default audio off. Mask private zones, faces and plates before durable video storage. Fail closed to metadata if masking or encryption fails. Retain original approved masked segments unchanged and label their processing history. Never describe them as unmodified sensor originals.

Provide explicit owner settings for recording windows, continuous archiving, evidence
retention and precise owner journey history, with access and deletion controls. Default to no continuous archive, precise route history off, temporary journey summaries expiring after 72 hours and explicit holds for selected incidents. Implement expiry precisely even when existing retention buckets differ. Show hold owner, review date, storage used and release controls. Retain only permitted aggregates for baselines. Propagate deletion and withdrawal to replicas, indexes and derivatives. Document backup expiry and prevent replay from resurrecting deleted data.

Export a human-readable timeline, structured JSON, selected approved clips, UTC and local offsets, gaps, software and rule versions, audit history and SHA-256 manifest. Include an offline verification command and altered-file test. Explain that hashes verify file consistency, not the truth of an observation. Preview redactions and omit exact location by default. Use established encryption libraries and platform key stores. Document key recovery, device loss, access revocation and restore drills.

Threat-model a stolen Pico, a shared household account, an unsafe phone, unwanted access to location history, notification previews and unauthorized exports. Apply least privilege, separate journey access from household viewing, reauthenticate for sensitive exports, audit access and hide location in logs and lock-screen text. No external telemetry, cloud inference or real outbound contact by default.

## 10. Operator experience

Extend the existing dashboard first. Provide responsive views for Home, Current journey (including a tactical **“Was I followed today?”** review), Patterns (macro correlation across time, distance and direction), Incident review, Evidence, Sensor health and Settings. Show last update, mode and reason, GPS quality, data gaps, time uncertainty, buffer coverage, sync backlog and available storage. Distinguish no observations from no coverage. Keep assets local, render untrusted content safely and support keyboard and screen-reader use.

Build an Android companion using the existing mobile stack if present, otherwise Kotlin and Compose. Prioritize the owner's Pixel Fold layout. Provide a large one-touch mark, clear recording status, pause, manual override, private review and pending-sync indicator. Work without Pico for owner marks and permitted phone inputs. Reconcile late events without double counting. Verify current Android permissions and supported APIs before implementation. For tracker alerts, provide a manual structured import when no supported integration exists. Never assume privileged access. Defer Android Auto until eligibility is verified.

Keep optional check-ins and trusted-contact sharing disabled until configured by the owner with a named recipient, clear preview, expiry, cancellation and test mode. Do not promise delivery when offline. No driver interaction should require reading detailed alerts while moving.

## 11. Execution order and acceptance

| Milestone | Ship | Demonstrate |
|---|---|---|
| M0 | Authority links, inventory, migration plan, baseline tests and capability matrix | Reproduce existing synthetic path without hardware |
| M1 | GPS replay, state machine, accepted event import, local rule engine and dashboard timeline | One offline journey, two manual marks, one tracker warning and a reconnect produce one coherent review |
| M2 | Parallel residential operation, zone episodes, cross-source correlation, bounded same-person and same-vehicle association probability and baseline analysis | Home stays active while Pico travels. Repeated frames count once. A macro view extracts a visible pattern over time and a tactical view answers “Was I followed today?” with time, distance and direction evidence where available. A lab MAC+IMSI bundle and blue-clothing appearance, or a vehicle observation and its selector, show an inspectable probability that improves with independent visits and falls on contradiction |
| M3 | Pico summary adapter, quality monitoring and resource controls | Invalid RF samples create diagnostics only. Active SDR service remains uninterrupted |
| M4 | Evidence buffer, private review, export, expiry and restore | Overlapping marks, power loss, disk pressure, late mark and checksum failure are visible |
| M5 | Android pairing, offline marks, location fallback and secure sync | An offline phone reconnects once without duplicate incidents |
| M6 | Field validation, deployment profiles, operator guide and rollback | Separate physical results from simulated tests, including gaps and failures |

**First runnable demonstration** — Provide one documented command using the existing simulator or an added project-native runner. It must run without network, GPU, radio, camera, phone or real coordinates after dependencies are installed. Use a frozen clock and deterministic IDs. Start a fixed home node and portable Pico. Simulate GPS jitter, departure, a traffic light, a tunnel, two distinct stops with manual marks, a duplicated tracker warning, a receiver overflow, a simultaneous home gate event, connectivity loss, restart, replay and return. Produce a readable journey summary, home timeline, machine-checkable expected results and an evidence manifest with explicit missing sources. Include a control trip with the same route and no safety events that produces no accompaniment review.

### Required regression tests

- Reject fresh, nested, legacy and disguised forbidden identifiers at both policy boundaries. Verify consent withdrawal and no sensitive values in error paths.
- Exercise no fix, stale fixes, impossible jumps, source disagreement, poor accuracy, manual pause, time-zone changes, reboot and out-of-order data.
- Test a busy street, repeated blue clothing, long single visit, neighboring masked zone, shared transit, nearby-only tracker scan and ordinary RF changes. Assert no identity or following claim.
- Test the same-person and same-vehicle association engine: a blue-clothing appearance matching the same MAC and IMSI in time and space, or a vehicle matching its selector, gains probability only with independent consistent visits, loses probability on contradiction, resists duplicate reports and missing coverage, reports incomplete selector bundles and missing GPS, stays below certainty and produces no persistent identity. Verify production reports unavailable selector evidence when identifiers are dropped.
- Show repeated observations across time, distance and direction, including different GPS coordinates and missing fixes. Assert that people and selector sightings are labelled as recurring observations, not identities, and that missing coverage or coordinates never invent a distance, direction or all-clear. Test a macro pattern review and a tactical “Was I followed today?” review on the same data.
- Keep the main-repository analysis and visualization test path synthetic-only: it must pass with no plugin checkout, live receiver, hardware or external network, so censored models can work on it safely. Verify synthetic provenance on every fixture and that host behavior does not depend on uncensored plugin work.
- Test delayed acknowledgements, duplicate delivery, expired replay, full disk, unavailable encryption, camera obstruction, brownout recovery, concurrent export and deletion, and unauthorized household access.
- Validate bounded memory, spool growth, end-to-end alert latency, camera frame loss, thermal throttling, battery draw when available and recovery time. Report workload, duration and hardware. Use a provisional target of two seconds for local mark acknowledgement under nominal load. Report measured percentiles.
- Track false alerts per covered home hour and per journey, missed scripted events, duplicate reviews and missing evidence. Publish denominators and separate simulated from field results. Avoid unsupported effectiveness claims.

Run the repository's documented setup, Ruff and pytest commands. Run dashboard smoke and state tests after UI/API changes, including role checks. Exercise local CI, container fault tests, schema migrations, mutation checks and appropriate build targets where available. Add mobile unit and integration tests. Use synthetic fixtures and isolated test databases. State exactly which commands passed, failed or were skipped and why. Never mark a physical test passed from a mock.

## 12. Handoff and ongoing governance

Deliver working code, reviewed schema changes, migrations and rollback, reproducible fixtures, updated architecture and threat model, a source mapping table, configuration examples without secrets, Pico preflight and operator runbook, dashboard and Android instructions, benchmark records and a short release checklist. Include a traceability table linking each milestone to code, tests, evidence and remaining gaps.

At each handoff, lead with what the owner can run today. Give the exact demo command, expected observations, changed files, test results, assumptions, unresolved hardware facts and next executable milestone. Keep the north star stable as implementation evolves. Update status in the roadmap and measurements in the benchmark log. Record explicit owner-approved changes to this mandate by date and rationale. Keep raw-feed plugins in their separate repository and this GitHub repository as the independent correlation and visualization consumer. Keep the main repository's analysis demos and tests synthetic-data friendly for censored models; send heavy hardware and raw-capture plugin work to the uncensored-model plugin repositories.

**Begin now with M0 and M1.** Continue through unblocked milestones. The measure of success is whether the owner can review a concerning event across home and travel, understand the limits of the evidence and preserve it safely even when the network fails.
