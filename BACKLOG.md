# Backlog

**[North Star v1.4](docs/NORTH-STAR.md)** governs product priorities and acceptance.
Earlier planning below is historical. Preserve measurements and open hardware checks.

## Correlation and analyst views (North Star v1.4)
- [x] Keep a synthetic-only analysis smoke path for censored models: run it with no plugin checkout, hardware, raw capture or network, and assert synthetic provenance on its fixtures. `scripts/multi_int_fusion.py`, `tests/test_multi_int_fusion.py` and the `multi-int-fusion` workflow ([guide](docs/MULTI-INT-FUSION.md)).
- [x] Add a shared correlation read model over accepted events (person/appearance episodes and selectors) with source lineage, coverage, distance, direction, expiry and withdrawal rules. `signalweave_analytics.fusion`; callers supply accepted unexpired events and withdrawal clears linked history.
- [x] Build a **“seen again”** view that stitches observations over time, distance and direction, including different GPS coordinates, and labels them as recurring observations rather than identities. Read model plus generated lab/production review pages.
- [ ] Build an interactive **macro** review workspace to filter, group, compare and export patterns across longer periods and sites, with rates per covered hour and coverage changes. The offline summary reports rates per covered hour, gaps and changes; dashboard filters and export remain.
- [x] Build a **tactical** review for one journey, day or recent window that answers “Was I followed today?” with cited events, gaps, uncertainty and alternative explanations. Generated offline `fusion.json`/`review.html`; dashboard integration remains in M2.
- [ ] Build the bounded **same-person and same-vehicle association probability** engine: link accepted selector observations (for example a blue-clothing appearance cohort with the same MAC and IMSI, or a vehicle with its selector) in time and space, start from a low prior, raise the probability only with independent consistent visits, lower it on contradiction, report evidence/uncertainty/gaps and keep it lab-first without a persistent identity graph (North Star §7, ADR-0058).
- [ ] Add the separate video/appearance raw-feed plugin (its own workflow and release cycle); keep the host correlated from accepted events only.

## Needs hardware
- [ ] Run benchmarks B1-B10 on the Pi 5 (research/HARDWARE-BENCHMARKS.md). Done 2026-12-14: B1, B2 (fails at 30 MSPS), B3, B9, B8/B10 broker stop and edge kill, partial B4; 2026-12-28: B8 spool write rate on the SD card. Left: B5 webcam (partial), B6 detector (partial), B7 GPS, B8 on an
  SSD, cable pull and power cycle, B4 with camera and GPS.
- [x] With the original radio stack (FPGA 0.14.0 with firmware 2.6.0) the bladeRF delivered 4.00x the requested rate (508 real samples, then 1524 held copies) and USB 3 capped at ~92 MSPS. The repetition is gone with a
  matched stack (FPGA 0.16.0, libbladeRF 2.6.0, rebuilt SoapyBladeRF; 2026-12-20 to 21, short checks, benchmark log). The
  SDR adapter detects and removes the copies (`rate_corrected`, experimental; checked once on the radio).
- [x] SDR: cause of the padded blocks: the FPGA image (0.14.0) was older than firmware 2.6.0 needs. What follows was seen
  with that image.
  Seen in libbladeRF's debug log (2026-12-14, metadata format, which SoapyBladeRF uses): a believable timestamp, 508
  higher than the last, on every fourth 2048-byte message; the three between carry none. Each read call then returns at
  most 508 samples and the reader cannot keep up (every read reports overflow).
- [x] SDR: at 1 and 2 MSPS the kept blocks are contiguous on the radio's own sample counter (2026-12-15, libbladeRF
  metadata format, 10 s per rate): each timestamped message is 508 counts after the one before. At 5, 10 and 20 MSPS
  (10 s each) all steps but two were 508: a jump at message 81 (next item) and one step of 507. Not checked against a
  known signal.
- [ ] SDR (old FPGA image; the matched stack's 4 s checks saw no timestamp gap, the start of a stream was not probed the same way):
  at 5 MSPS and above there is a jump after a stream starts (30 of 30 openings, by message 81, a gap of up to 47k samples at 20 MSPS; C probe
  with SoapyBladeRF's buffer numbers). Every read opens a new stream and the adapter discards only 8192 raw samples, so
  the jump lies inside what a measurement keeps.
- [x] SDR: reads through SoapySDR stalled at 5 MSPS (2026-12-14, experimental). The adapter set the sample rate before
  every read, even to the same value, while SoapyBladeRF still had the stream running (`deactivateStream` does not stop
  it); a USB transfer then timed out and reads on that handle failed from there on. Each read now closes the stream,
  tunes and sets up a new one. Through the adapter at 5 MSPS, old and new code alternating in one session, 120 trials
  each of 3 measurements: the old code had a failure in 31 trials, the new code in none. That setting the rate is the
  trigger rests on a smaller split (rate only 3 of 25 trials of 3 reads, frequency only 0 of 25).
- [ ] SDR: why setting the rate of a running stream times a USB transfer out is not known (libbladeRF, firmware or FPGA).
  Not tried: a newer libbladeRF or FPGA image. From the libbladeRF 2024.05 source, not proven by a test: a stream error
  that arrives while no read is waiting is never noticed by `bladerf_sync_rx`, which is why the handle did not recover.
- [x] SDR: with the old FPGA image every measurement through SoapySDR was flagged `overflow` (strict checks with the matched
  stack passed at 1, 5, 10 and 20 MSPS). Cause found (2026-12-15), not in the adapter:
  the padding is in the radio's stream also with libbladeRF's plain format; in the metadata format, which SoapyBladeRF
  uses by default, the three padding messages carry no timestamp and libbladeRF reports an overrun on every read (one
  overflow return after every 508 samples). The adapter keeps the flag. Owner's choice: the stream argument
  `meta=false` gave no overflow returns and kept up at 20 MSPS (with the default, 2 s of signal took 5.3 s to read),
  but then a real loss cannot be reported at all.
- [x] SDR: the radio no longer streams between measurements (2026-12-15): each read closes its stream. In 20 idle
  seconds after a read, before: 0.6 s CPU and 39k USB interrupts at 2 MSPS, 5.0 s and 394k at 20 MSPS; after: none.
  160 rounds over 1, 2, 5, 10, 20 MSPS, 800 of 800 measurements succeeded.
- [x] SDR: `poll` no longer waits for the radio: a SoapySDR source is opened, read and evaluated on a worker thread
  (poll at most 0.4 ms on the Pi, 2026-12-14). A driver call that never returns cannot be interrupted: the sensor turns
  degraded, then failed, and stays so until it returns or the edge is restarted.
- [x] SDR: a failed read of one band no longer drops the bands measured before it in the round (they travel with the
  error in `partial_events`; in-process adapters only). The bands after it are still not measured. After such a round
  the adapter is not `ready` until a whole round succeeds, so a band that keeps failing reaches `failed` also with a
  `period_s` over 120 (tested with a fake device).
- [x] SDR: no `ok` heartbeat before the first measurement has been handed out, also after being switched on again.
- [x] SDR: very quiet input is no longer flagged `rate_suspect` when its repeats are what independent samples would
  give (tested on synthetic noise only). The radio tried did not get that quiet: at minimum gain, noise of 0.84 steps
  and 14% equal neighbours, under the 25% where the check starts.
- [ ] SDR: the price of that: in very quiet input some real repetition passes unflagged. Synthetic noise of 0.2 to 0.3
  converter steps, 20 buffers per case: with 5% of samples duplicated or overwritten at random none was reported; with
  10 to 20% many were not.
- [ ] SDR: libbladeRF writes some messages to standard error by itself, past SoapySDR and our log filter. In the source of version
  2025.10 (read, not tried) one kind holds a serial number: a gain calibration file made for another radio. No such file is part of our setup.
- **Two radios on one node:** while one is asked for its serial number, driver messages of the other are logged without
  their text, so an error of its device can lack its detail.
- **An event a viewer may not read, and a viewer's camera totals:** a sensor that never described itself (such as a plugin that fails to) and whose only
  event is in a zone that is not shown, or a presence report, may still change what a viewer reads about the cameras. Rare: nodes describe their sensors.
- [ ] SDR: quiet input that is also padded (this radio's defect) stays `rate_suspect` below about 0.8 steps of noise
  (synthetic), because chance equalities stretch the held runs.
- [ ] SDR: a few real measurements still come out `rate_suspect`, cause unknown (1 of 800 in the run above, 1 of 500
  with the previous code, 1 of 1415 in the earlier soak).
- [ ] SDR with the matched stack: a cold boot, a calibrated reference, and 30 MSPS (failed the strict check four times with
  overflow).
- [ ] Monitor (QDTECH MPI7002): the Pi detects it at the right mode; the user reported that it needs its own power feed (not measured).
- [ ] gpsd adapter against a real receiver; chrony offset/jitter as clock-quality input. Partly done 2026-12-19 (a connection check, not a
  measurement; nothing recorded in HARDWARE-BENCHMARKS.md): a u-blox 7 (USB 1546:01a7, `/dev/ttyACM0`, `/dev/gps0`) on the Pi 5 "pico" with gpsd 3.25
  running; `gpspipe -r` showed NMEA flowing (`RMC` status V, `GSA` mode 1: no fix) and `gpspipe -w` TPV mode 1 with 1 to 2 satellites seen and none used;
  the repo's `GpsdGps` adapter (current main, run on the workstation through an SSH tunnel to the Pi's gpsd port) connected and emitted `gps.fix` with
  `fix: none`, quality flag `no_fix`, score 0.2, `satellites: 0`, `provenance.synthetic = false`, 12 events in 25 s at `period_s` 2. Not done: any
  event with a fix (the receiver had no sky view; the owner expected none), PPS, `clock_offset_ms`, chrony offset and jitter (B7). The adapter has since run on
  the Pi under the supervisor (2026-12-24, no fix).
- [ ] Camera: detector accuracy and false positives on the actual scene; zone and mask setup.
- [x] Camera: a real person walking past the live camera was counted once, as the owner confirmed (2026-12-15, one
  trial, experimental).
- [ ] Camera: second live trial (2026-12-16, Pi 5, `scripts/pi_quickstart.py` 30 min over Wi-Fi, lit room, simulated radio,
  experimental, one scene, one trial; evidence in `research/overnight/20261216T035908Z-w8/`). The owner walked past about 6
  times (no times kept). In the first 8 minutes the real webcam produced 6 person tracks, all closed: one 2.9 s track
  with a direction (left to right), four "stationary" tracks of 3 to 7 s, one 0.0 s track (entered and exited in the same
  frame, likely a flicker) and one held 61 s (the owner standing still, or a static false detection; not known). The run's
  totals count 21 real-camera events (adapter, zone and health messages included), 0 degraded or failed reports. The
  per-track detail after 04:07 was lost, because the script deleted the server database on exit (now exported first, see
  the camera report tool). So: tracks and passes are of similar number, but track quality is mixed and no detection rate
  or false-positive count can be stated; nearly all reported directions were "stationary" (cause not established).
- [ ] Camera: detection rate and false positives are unmeasured (more passes, faster walking, poor light). In the five
  60 s runs at 30 fps (of eleven), with nobody known to be in view, the detector reported a "vehicle" in most frames and a
  "person" 7 times (2026-12-15); what caused that is unknown. Not reproduced at about 00:15 local the next night, room
  dark (mean brightness 2 to 3 of 255): no box scored even 0.1 in six 60 s runs at 7.5 and 30 fps, nor in three 45 s
  runs with gain, gamma and exposure turned up (the picture was mostly noise; settings restored). So whether it was a
  static false positive is still open; it needs a run in the light the first one had, recording box position, size,
  score and frame difference.
- [x] Camera measurement tooling (tests only, not run on the Pi or a real camera): `scripts/pi_quickstart.py` with
  `--camera` now writes `camera-events.jsonl` into the evidence dir before the server database is removed (the real
  camera's events only; event type, time, track id, direction, dwell, quality flags), covered with the fake shell in
  tests/test_pi_quickstart.py. `scripts/camera_report.py` turns that export or a core.db, plus an optional passes file
  (walk-by times, idle windows), into a markdown report: tracks, hits and misses per pass, false tracks, 0 s and long
  dwell, direction counts, precision and recall only with passes (tests/test_camera_report.py, synthetic fixtures). The
  report says every time that it is one scene and one trial. Still to do: a real run with a passes file; nothing about
  detection rate is measured yet (the item above stays open).
- [ ] Camera: direction is almost always `stationary` in the real run (2026-12-16, 1 of the 6 tracks seen in the first 8 minutes had left/right). Checked
  the tracker (tests/test_vision.py, synthetic crossings): a person crossing the frame at 4 to 8 fps and 3 to 7 s is
  reported `right`/`left` correctly, so no tracker bug was found and behaviour is unchanged. What the tracker does
  explain: a step between detections larger than a box width gives IoU 0 and a new track each time (no event at all,
  not `stationary`), and a pass under about 1.8 s is never confirmed. So the `stationary` tracks were probably objects
  that did not move (a static false positive, which fits the vehicle/person detections seen earlier) or people who moved
  less than 0.05 of the frame. Unconfirmed: the real run's per-event data was deleted with the database; rerun
  `pi_quickstart.py --camera` (it now keeps `camera-events.jsonl`) with timed walk-bys and `camera_report.py`.
  Since ADR-0036 a track is also looked for where its own speed leads, so one missed detection no longer ends it. The first two boxes must still overlap.
- [x] Lines (ADR-0038): drawn in the editor, by mouse, finger and keyboard, and shown in tables and the CSV report. A camera without lines says so, which tells it from a node that is
  too old. Checked with made-up answers in Chromium only: no real camera, phone or screen reader.
- [x] Lines: a line that was not named by its camera has the reason `line_not_reported` and words of its own.
- [ ] Lines: the tables of lines show only how long a line was watched, not why not.
- [x] Lines: a table of the last 8 weeks on the Activity view (experimental).
- [x] Zones: drawn with the keyboard too (experimental): Tab to the pen on the map, arrow keys to move it, Enter for a corner, Backspace to take one
  back. Tried in Chromium only, with no screen reader.
- [x] Revert of zones (experimental): a report now says how many zones it has, as that of the lines does, so one that broke off is not certain: no zone
  change is taken until the rest arrives, so no revert starts from a part. A node says so only with this software, and a server older than the node refuses that one event.
- [ ] Revert of zones: a camera's first report with the number of zones that breaks off before that number (after the number of lines) is still taken for
  whole, and the check of a camera's setup (`cameras.py`) holds back only a report that has the number.
- [ ] Lines: count at a real camera, by hand and by the line. All numbers in ADR-0038 come from made-up boxes. The count check (ADR-0030) can do this for a line, one way at a time.
- [ ] Camera: do count checks at a real camera with people who pass sideways, before and after ADR-0036 (camera software 0.0.2 and 0.0.3). Zone counts are
  expected to go up where people pass quickly one at a time, and down where several are in view. Look at doors, and at one person who goes
  to a door and comes out again within five seconds (now two visits, before one). At a busy place count who is missed and who is counted twice
  apart: the net count hides it. Only made-up tracks were tried (`scripts/tracker_cases.py`). Measure the cost with many tracks on a Pi too.
- [x] Camera: when the clock is set back while somebody is in a zone, the exit carries no dwell time (not known), never one below 0, and it is not lost.
  Checked with made-up tracks (`clock_back` in `scripts/tracker_cases.py`), not at a camera. A step of up to about a second counts as no time.
- [x] Camera: the detector turns off onnxruntime's idle-thread spinning (2026-12-15, Pi 5, `max_fps` 8, three 60 s runs
  each way: 162% to about 103% of one core at 7.5 fps, 180% to about 116% at 30 fps; median detection 36-38 ms to
  43-45 ms, processed rate unchanged). Dark room; not measured with objects in view.
- [x] Camera: `min_hits`, the zone-change debounce and the motion detector's background history and warm-up are
  timed, not counted (`hit_period_s`, default 1 s, the old once-a-tick rate; the detector's learning rate follows the
  frames' timestamps). Unit tests at 1, 2, 8 and 25 fps (tests/test_vision.py), fake live camera tests; not run on a
  real camera. A pass shorter than about 1.8 s is no longer reported at default settings (lower `hit_period_s`).
- [ ] bladeRF through SoapySDR: rates, overruns, DC spike, calibration offset.
- [ ] Real udev rules and `devices:` entries; hotplug recovery.
- [ ] Presence against real phones: sleep behaviour and a sensible `away_after_s`.
- [ ] Camera reconnect against a real device that is unplugged and replugged.

## Needs a decision or review
- [x] Licence chosen: AGPL-3.0-or-later (ADR-0006). Still open: name the copyright holder and decide on a contributor policy before accepting outside contributions.
- [ ] Obligations before publishing images: OpenCV/FFmpeg notices and Debian base-image source offers (research/LICENCES.md).
- [ ] Legal review (docs/PRIVACY.md), which gates face/plate recognition research.
- [ ] Whether to run Frigate instead of the built-in camera pipeline.

## Anti-stalking suite (2026-12-27, experimental, ADR-0045)
- [x] Name and scope (docs/ANTI-STALKING.md); a moving node changes its radio settings (ADR-0046); sweep (ADR-0047); timeline (ADR-0049);
  handover bundle (ADR-0050).
- [x] Unrecognized devices: times, counts and a map of the node's positions (ADR-0048).
- [ ] Try it on a real network with a GPS fix.
- [ ] Try the moving node on the road, and the sweep with a real tracker.
- Limit: unrecognized devices are only those that exchanged traffic with the node; a connected idle device stops being
  counted.

## Known minor defects and gaps from the merged work (2026-12-28 and 29)
- [ ] Home Assistant: a presence entity whose events were deleted before core recorded what it published stays on the
  broker; remove it by hand. Removal runs only while core runs with `SW_HOMEASSISTANT=1`. Not tried with a real broker.
- [ ] Core accepts stage `audit` on any event type at ingest, and some readers skip that stage.
- [ ] Camera: after the clock is set back an exit can carry an earlier time than its `entered` event.
- [ ] A camera run as an isolated plugin is not told which zones are masked, so it gives no detection boxes and no zone
  suggestions.
- [ ] A rule for people, animals or packages on a motion-only camera says "could only see motion, not vehicles".
- [ ] A line passage that the node tells only when a track ends, after a count check's result was fixed, shows as a miss.
- [ ] Events stamped in the future are no longer bounded by the node's rate limit: each is parsed and checked, none stored
  (THREAT-MODEL.md, T5).
- [ ] The Radio page's and timeline's lists of changed radio settings were not tried in a browser.
- [ ] Certificate reissue that keeps the names, and the rewrite of a node's switch installer: tested with stand-ins, not
  tried on a Pi.

## Software

- [x] Speed: `sensor_status` (behind `/api/sensors`, `/api/adapters`, `/api/first-run`) read every event of a node
  several times (2026-12-20, perf-1). It now lists sensors by hopping along `ix_events_sensor` and seeks per sensor
  (`ix_events_sensor_ts`); `/api/first-run` asks once instead of twice. Output unchanged:
  tests/test_perf_golden_sensor_status.py (recorded from main's code, then passed after the change). Old and new code
  alternating in one session on one 90-day simulated database (655,520 events, 7 runs each, `nice`, machine load
  average 11 to 18 from other agents, tmpfs): `sensor_status` median 7507 ms (min 6808, max 9171) to 0.6 ms (0.4 to
  0.9); `/api/sensors` 6716 ms (6156 to 9302) to 8.2 ms (5.9 to 9.5); `/api/first-run` 23039 ms (13396 to 33764) to
  14.0 ms (12.7 to 18.5); `/api/adapters` 7878 ms (4991 to 13227) to 103 ms (77 to 386; what is left is reading the
  `sensor.adapter` events, not changed). Index build on that database: 1.3 s and 1.4 s. Core builds the indexes at start
  (`backfill=True`), the API never does (an old database is only slow until core has started). PostgreSQL: same
  indexes in `PG_SCHEMA`. Not measured: ingest throughput with the two extra indexes, their size on disk, the 30-day
  case, a plan check on PostgreSQL. A sensor that sends no `sensor.health` makes the health lookup walk back through
  its events (as before, through `ix_events_type_ts`).
- [x] Run CI: the workflow ran on GitHub (2026-12-16); the first run on `main` passed dependencies, test, stack (Docker) and image.
- [ ] arm64 image: a CI job (`arm64`) builds it on a native arm64 runner and runs it with the three compose smoke tests.
  Never built or run on a Pi; the vision flavour and the plugin sandbox are not run on arm64 (docs/RELEASING.md).
- [ ] Tools for the proofs on an installed node (docs/PI-OPERATIONS.md, experimental):
  - [x] `scripts/pi_reconcile.py`: every event of a window reconciled by id (`window`, `watch`, `restarts`). SQLite core only.
  - [x] `restarts --count 10` and a reboot of a Pi, then `window`: no event lost (2026-12-28, benchmark log).
  - [ ] Run `watch` over an unbroken 72 hours.
  - [x] `scripts/bench_spool.py`: spool write rate and WAL size (B8). Run on the Pi's SD card (2026-12-28, benchmark log).
  - [ ] Run it on an SSD.
- [ ] Package hashes, image signing and pinned CI actions (ADR-0013, partly implemented):
  - [x] Hash-pinned `requirements-base.txt` / `requirements-vision.txt`, Dockerfile `--require-hashes` with a `FLAVOUR` argument; `scripts/check_hashes.py` (offline, also in ci_local.sh and ci.yml) and `tests/test_supply_chain.py`. CI's `image` job builds the base flavour from these files for amd64 and arm64; the vision flavour has not been built in CI.
  - [ ] Image signing: procedure written in docs/RELEASING.md, never executed; no image is published.
  - [x] Pin actions by commit id (2026-12-16): all 8 `uses:` in ci.yml pinned with the tag in a comment, ids resolved and verified read-only with `gh api` (tag ref, dereferenced if annotated, then `commits/<sha>`); `check_hashes.py` now fails on any non-40-hex reference, tests in `tests/test_supply_chain.py`; Dependabot is the one tool (no Renovate config existed), with ignores for python major and minor bumps (3.12 to 3.13 is a minor change) and prometheus `latest`. The pinned workflow runs on GitHub and Dependabot has opened PRs (merged 2026-12-16).
- [x] Read-only property zones map and adapters list in the dashboard (reported by the nodes; masks never shown).
- [x] Settings pushed from the dashboard (ADR-0010): enable/disable adapters, zone editor on the map. The zone editor can draw over the privacy-masked camera preview frame (a checkbox, off by default, offered only when the node has one camera because /api/preview is a single frame; the same normalised coordinates, masks never shown; the frame is dropped when the preview goes away; checked by tests/dashboard_smoke.py in a browser, 55 passed on simulated data). Not yet: adding adapters or changing sources remotely (kept off on purpose).
- [x] Server/edge split tested as two separate compose projects joined only through the LAN address and a published port (tests/two_host/*.sh: baseline, partition and heal, impaired link, identity and ACL, settings pushes). One machine, not two: this host's rootless networking lets containers on different networks reach each other, so those checks are counted as skips. Still not tested: two physical machines, a real router/NIC/MTU, tc-style loss.
- [ ] Findings from those tests to decide on:
  - [x] Another node's credentials could take over a node's MQTT session by using its client id (T20): fixed with `use_username_as_clientid true`, covered by tests/compose_secure_smoke.sh (fails without it) and the two-host identity test.
  - [x] On a slow link the edge sent one message per round trip (about 1.6 events/s of about 4/s at 600 ms round trip).
    It now publishes a window of events (ADR-0012): 176 to 188 events in 45 s against 69 in the same test.
    The "no gain" first measured came from running a stale `signalweave:local` image.
  - [x] Two-host scripts run whatever image is tagged `signalweave:local`. Use `tests/two_host_run.sh`, which builds it
    first. The results recorded for `main` on 2026-12-14 (final pass) ran an image built from the pipelining branch.
    Repeated 2026-12-16 on `main` at 20851ce, image built by `tests/two_host_run.sh` from that tree, host `alto`
    (rootless podman, amd64), one scenario at a time: baseline PASS (2 skipped, 202 s), partition_and_heal PASS
    (0 skipped, 230 s), flaky-link PASS (1 skipped, 413 s), identity-and-acl PASS (1 skipped, 94 s), commands_over_split
    PASS (1 skipped, 268 s). All five passed on the first run; the skips are the network-isolation checks this host
    cannot assert (single machine). Scripts unchanged.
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
    a row (2026-12-15, one machine) passed: 1618 B swallowed in the first and 1240 B in the other four, 0 B delivered, 8 events
    without a PUBACK in each. With the cut not made (diagnostic copy) the phase fails: 0 B swallowed, and with the
    older checks only printed, 0 events without a PUBACK (the older "stored but unconfirmed" count was 4, so it
    could not tell). The observer also counts redeliveries itself now: the old difference of two reads once gave -8,
    and a low baseline could have passed the dedup check with no redelivery.
  - [x] `flaky-link.sh` reported SKIP if no redelivery was seen. Now every event core stored whose acks the cut removed
    must be delivered again, confirmed at the edge and stored once. Three passes in a row (2026-12-15, one machine,
    8 such events each). Diagnostic copies (baseline, then the acks-lost phase) failed it: edge never redelivers
    (8 of 8 not delivered again), core does not answer a redelivery (8 unconfirmed after 120 s), core stores it twice
    (8 readings twice).
  - [ ] `commands_over_split.sh`, restart step: cause unknown, possibly lost events; not reproduced since, which is not the same as solved.
    It failed once (2026-12-16: fewer than 4 events in core within 90 s of `restart`), and in one diagnostic run core lacked the edge's
    start-up health and node.status events while the edge spool had nothing unsent. That was on SQLite 3.46.1.
    On 2026-12-22 `tests/two_host/edge_restart.sh` repeated only the restart step and reconciled every event by id (one amd64 machine,
    every second restart after a stop of core with its broker session wiped):
    - SQLite 3.46.1, all sensors on, 24 restarts: 177 spooled, 177 accepted, 177 stored, 0 rejected, 0 unexplained.
    - SQLite 3.54.1, all sensors on, 24 restarts: 188, 188, 188, 0, 0 unexplained.
    - SQLite 3.54.1, 24 restarts, the last 12 with the weather sensor switched off by a push sent while the edge's network was cut:
      182, 182, 182, 0, 0 unexplained.
    - Each run had all 25 node.status and 100 health start-up events. The full script passed 3 times in a row, twice over.

    Candidates:
    - (a) core acknowledges an event it did not store: not seen in 72 restarts. Core at 78a4267 answered "rejected" when its database was
      damaged, and the edge then dropped the event (fixed 2026-12-22, see the damaged database entry below). Not shown to be the cause.
    - (b) start-up events never spooled, or lost at SIGTERM: not seen; covered without podman by `tests/test_delivery_and_privacy.py`.
    - (c) repeated ids: possible for start-up health events only if the clock comes by the same second again (next entry); it cannot
      explain missing node.status events, whose ids have a number per run. Not seen in the loops.
    - (d) the script's comparison and its "more than 3 events" threshold: no fault found (a start sends 5 new events); left as they were.
    - (e) SQLite WAL-reset bug: real in 3.46.1, not shown to be the cause and not ruled out. Clean loops on 3.54.1 say nothing about the
      original failure on 3.46.1.

    Not ruled out: a rare race; (e); the switched-off state on 3.46.1; the original run's exact history of cuts and probes. If the wait
    fails again the script prints core's answer for each event id and what core holds; ABSENT after "accepted" or "duplicate" is a lost event.
  - [ ] Start-up health ids repeat within one second: the id comes from sensor, state, whole second and install number (ADR-0016), so if
    the clock comes by the same second again (set back, or the simulated clock, which starts at midnight on every start) the spool silently
    drops the later start's health events; its node.status is kept. A test pins this. Adding the run number fixes it but changes ADR-0016's
    rule that a restarted edge re-creates its own ids, and three tests in `tests/test_duplicate_nodes.py`: owner's decision.
  - [x] SQLite WAL-reset bug in the image: the base image's 3.46.1 (Debian trixie, no backport) can lose committed events or damage core.db,
    because core and the API are two processes on it. `scripts/sqlite_wal_race.py` damaged a database in 2 of 12 runs of 25 s on 3.46.1 and
    in none of 12 on 3.54.1 (2026-12-22, one amd64 machine under load). The image now installs Debian forky's 3.54.1-2, pinned by sha256
    (docs/RELEASING.md).
  - [ ] SQLite pin: the arm64 package is hashed, built in CI and run there on a native runner, never on a Pi; the other two-host scenarios
    were not run on the new image (CI runs the compose smoke tests and the container plugin test); no tool updates the pin; servers without containers use the host's
    SQLite and core does not warn about an affected version.
  - [x] The edge spool records what core answered for each event (`outcome`: accepted, duplicate, rejected, other).
  - [ ] After the link goes silent the edge needs 15 to 30 s to notice, depending on when the next keepalive ping is
    due (seen: about 15, 16, 22 and 23 s); measured, not a defect.
  - [x] Two edges given the same node id: event ids now carry a per-install number, and core flags the node (`node.conflict`, ADR-0016). Detection takes about 15 minutes and refuses nothing; adapters other than `sim-*` choose their own ids.
  - [x] `node_conflict` and `_note_conflict` measure with `seconds_since`: after the clock steps back, reports that arrived
    "in the future" no longer count towards the flag, and a step under a second does not record it again.
- [x] Out-of-process plugins (ADR-0011, experimental; unavailable on stock Raspberry Pi OS: its kernel has no Landlock, so plugins refuse to start there): Landlock + seccomp + limits, every event checked. Verified inside the project image under rootless podman (tests/container_plugin_smoke.sh); CPU limit and `plugin.toml` manifest added, and a plugin in the full TLS compose stack passed once (tests/compose_plugin_smoke.sh, amd64). Not yet: Docker on a real host (CI runs the container plugin test with Docker), a real third-party plugin, testing on arm64, plugin signing, confining the built-in adapters.
- [x] Plugins where the kernel has no Landlock: `backend = "container"` (ADR-0014, experimental), one rootless podman container per plugin (no network, read-only root, all capabilities dropped, no-new-privileges, pids/memory/cpus limits, local image only, same validator on every event). Verified 2026-12-16 on amd64 with rootless podman 5.7.0: `tests/test_container_plugins.py` (stand-in engine) and `tests/container_backend_smoke.sh` (real podman: facts inside the container, events through the validator, refused events, a hang and a crash each leave no container, stop removes it). Cgroup controllers were delegated on that host, so the limits were reported as enforced but not exercised (no test hits the memory, pids or CPU limit).
  - [ ] Not verified: the plugin sandbox in an arm64 image (CI runs the image, not the plugins), a Raspberry Pi, a host whose kernel has no Landlock (here Landlock also applied inside the container), `--device` passing, Docker, a host without cgroup controllers, a full compose stack.
- [x] Summary reads only camera health and the rain flag instead of every heartbeat and observation: same answers, about 3.5x faster (synthetic, one host: 35 days 0.98 s to 0.32 s, 365 days 12.7 s to 3.6 s).
- [x] Rollup for long-range queries: rain per 15 minutes, kept in step with deletion by triggers (ADR-0015).
- [x] One-year summary under 1.5 s: 0.75 s (median of 5, 951,920 synthetic events, load about 2, 2026-12-14). Under heavy load (18) it was 1.25 to 1.78 s.
- [x] Seasonality and weather in baselines (synthetic data only, no new event types or metadata keys; `rain` comes from the existing `weather.observation.raining`). `/api/summary` now has `baseline_hour_of_week` (usual arrivals per hour of the week, median over past same-weekday days, also for wet and dry days; a cell with fewer than 3 days is null) and each anomaly says its `stratum`: a day is compared with same-weekday days of the same rain stratum when at least `min_history` exist, else with all of them. Verified by unit tests in tests/test_pipeline.py (stratified verdicts, fallback, quiet hours count as 0, skipped days, min-days null). Not done: the dashboard does not show the new grids; no check on real data. One-year summary timing could not be confirmed under 1.5 s here: the machine was at load 25 to 30 from other jobs (main and this change both measured 1.8 to 2.7 s on the same database, indistinguishable); the added work is one pass over the arrival events (about 3,000 a year: 15 ms in isolation).
- [x] PostgreSQL option, **experimental** (ADR-0017): `signalweave_core/storage_pg.py` behind the storage seam, chosen only by a
  `postgres://` address in `SW_DB_PATH` and the optional `pg` extra (psycopg 3); SQLite stays the default and unchanged. Ports the
  queries, the rain rollup triggers (ADR-0015, plpgsql), the retry error class, size, and an advisory-lock write lock for the
  audit chain and command queue. Verified against a real PostgreSQL 16 (podman image already on this machine, `--pull=never`,
  2026-12-16) by `tests/test_postgres.py` (7 tests; `tests/postgres_run.sh`): the same two simulated days give the same answers
  from SQLite and PostgreSQL for every query method, the same rollups and audit chain, also after range deletion, retention and
  delete-all, consent withdrawal, commands, concurrent audit writers, a dropped connection. Not proven and not done: those tests are
  skipped without `SW_TEST_PG_DSN`, so the default CI run does not cover this backend; no timing (the one-year summary was not
  run on it); deletion is **weaker** than SQLite's (no `secure_delete`; dead tuples until VACUUM, old images stay in WAL,
  replicas and backups); core does not reconnect after a lost connection; not in the image, lock files, compose files or the
  two-host/Pi scripts; the API and dashboard were not run against it; only PostgreSQL 16 with one client. SQLite path
  unchanged: one-year summary on the same database, median of 5, base 0.879 and 0.844 s, this branch 0.855 and 0.848 s
  (load about 3, 2026-12-16). CI as run here: ruff clean, `node --check` clean, pytest 678 passed, 8 skipped (7 PostgreSQL
  tests without `SW_TEST_PG_DSN`, one other); with a server, `tests/postgres_run.sh`: 7 passed.
- [x] PostgreSQL parity, **still experimental** (ADR-0017, round 3, 2026-12-16): (1) the test suite runs on either backend:
  `SW_TEST_DB=postgresql://...` in `tests/conftest.py` gives each `CoreService` a database of its own, unchanged without it.
  Verified: `tests/` on SQLite 685 passed, 9 skipped; on PostgreSQL 16.16 684 passed, 10 skipped (the `sqlite_only` tests,
  each with its reason); `tests/test_postgres.py` with a server 8 passed. The 60 first failures were SQLite-only test and simulator code, fixed by
  `CoreService.throwaway_data` and the storage seam, not backend bugs. (2) `scripts/soak_backends.py --days 365`: 951,920
  synthetic events into both, no drift in query results, `/api/summary`, rollups, two retention sweeps, a range deletion or the
  audit log; it found one real backend bug (parallel VACUUM fails with `DiskFull` in a container with 64 MB `/dev/shm`, fixed).
  Timings with PostgreSQL slower than SQLite (load 15.8 vs 26.8 s, retention sweep 3.2 vs 12.8 s, summary 0.93 vs 1.77 s) on a
  machine at load 2 to 6, not idle. (3) Not verified: other PostgreSQL versions (only 16.16), a server on another host or
  network, TLS, concurrency under load, reconnect, a longer soak, the dashboard in a browser, compose files and the image.
  Details in ADR-0017. Run: `SW_TEST_DB=... .venv/bin/python -m pytest tests` and `SW_SOAK_PG=... python scripts/soak_backends.py`.
- [x] Dashboard: a failed sign-out (server error or unreachable) now clears the page and says the session was not ended.
- [x] Tests: the thresholds of tests/two_host/baseline.sh depended on the simulated time of day. The scenario now runs the
  shipped sensors plus a simulated weather sensor every 2 s; thresholds unchanged, waits back to 45 tries. Computed with
  the edge code and an in-memory transport at two start times in each hour of 7 days: 50 s after start the shipped config
  had fewer than 25 events in 238 of 336 starts (fewest 15), with the extra sensor in none (fewest 43). The scenario
  passed in a quiet hour (03:59 UTC, 2026-12-15): 25 events 14 s after the edge started.
- [x] Dashboard smoke without arrivals crashed; it now fails with a message and lists the checks that need one as not run
  (`SW_EXPECT_ARRIVALS=0` for a server where none are expected). Run against a local API with simulated data.
- [x] Dashboard smoke: "handover: two refreshes are still loading at sign-out" saw 3 held requests instead of 2 in
  3 of 9 runs. Cause, from request timestamps in instrumented runs (1 failure in 12 runs, with the page's interval
  list logged): not a timer (the 10 s interval made by the last refresh had never fired) and not a product fault. The
  third request was a `/api/presence` sent 44 ms before the clicks. `tab("Overview")` returns once `#feed` has a row,
  and the checks after it are met by what the first sign-in's refresh drew, while the clicked refresh is still
  between its `/api/zones` and `/api/presence` requests (about 50 ms apart): when the script began holding in that gap,
  that request was held too. The script now counts the preview requests it answers (one per refresh, the last thing a refresh asks for), waits
  for the sign-in refresh's and the click's, and then for no API request to be loading before it holds, and records that as its own check. It also checks that the two held refreshes send no further request once they are answered after sign-out.
  Measured (2026-12-15, local API with simulated data, admin and viewer accounts, API restarted for every run): 30
  consecutive passes of the fixed script. Four copies of the app, each with one defect, all fail: (1) a refresh timer that
  survives sign-out fails "no refresh timer survives sign-out" (5 requests after sign-out); (2) answers from an earlier user
  drawn after sign-out (the stale-answer guard in `api()` removed) fails "the admin's late answers are not drawn" and, with the final script, "the admin's late answers start no further request" (4 previews) and "no
  script errors"; (3) presence box not cleared fails "nothing of the admin's is left for a viewer" and three other checks;
  (4) requests started after sign-out (a late presence answer ignored, the chain goes on) failed only "late answers are not
  drawn" until the check "late answers start no further request" was added, which then fails too (4 preview requests, not 2).
  Running about 20 times
  against one API hits its login limit (429, "too many attempts"): restart the API between batches of 10.
- [x] Round 3 audit of the code merged on 2026-12-16 (branch `feature/r3-audit-new-code`; probes and mutation, synthetic data, one host). Four fixes, each reproduced first:
  - PostgreSQL storage: (1) a malformed address (`postgresql://u:pw@[::1`) was echoed whole, password included, in psycopg's
    `ProgrammingError`; now `ValueError("the PostgreSQL address cannot be parsed")` and refused-connection errors have the address and
    password replaced. (2) After the server dropped the connection every call raised until a restart (probe: `pg_terminate_backend`, then
    two ingests both raised); a dropped connection is now replaced at the next statement outside a transaction (the open one fails, is
    not acknowledged, and is retried by the edge). (3) The connection no longer leaks when `SET lock_timeout` fails. Tests in
    `tests/test_postgres.py` (10 pass against PostgreSQL 16 in podman; with the old `storage_pg.py` the lost-connection and address tests fail).
  - Container plugins: podman's `--memory N` alone leaves swap at N more (measured `memory.swap.max` 67108864 with `--memory 64m`, on a host
    with 8 GB swap all in use); the command line now has `--memory-swap` equal to `--memory` (measured 0). Argv test updated;
    `tests/container_backend_smoke.sh` passes with real podman and leaves no `sw-plugin-` container.
  - Baseline: `detect_anomalies(min_history=0)` raised `StatisticsError` (median of nothing); it now needs at least one prior day.
    Weekdays are parsed once instead of per pair of days: 400 days 59 ms to 10 ms. Test added. One-year summary: 1.23 s median of 7 at load 17-19
    on 20 cores (not idle; the 1.5 s target holds even so, `scripts/bench_summary.py --days 365`); on an idle machine 0.75 s was measured earlier.
  - Looked at, no defect found: SQL placeholders (`?` to `%s`, `%` doubled; JSON paths go through `_checked`; all values are bound), a NUL
    in any identifier field is refused by validation before storage, the two rain triggers against SQLite on the simulated days (existing
    tests), advisory-lock timeout (10 s, `LockNotAvailable`, transaction state reset), no connection left open after the tests, events from
    a container are validated by the same `_checked` as the process backend (existing test), the container has no network, `--read-only`,
    no capabilities, `no-new-privileges`, pids and cpu limits, DST and short or empty series in `rain_by_day`, `hour_of_week_baseline` and `detect_anomalies`.
  - [x] Fixed in round 4 (`feature/r4-audit-leftovers`), each reproduced with a test first: (1) a plugin container left after the edge was
    SIGKILLed is removed at the next start of the same sensor: containers carry `signalweave.owner=<id>`, the id a hash of OS user, node id,
    sensor id, Python prefix, working directory and optional `container_owner`, and the sweep matches `signalweave.plugin=1` plus that owner only (another edge, node or sensor is
    never touched; two edges of one user with the same node and sensor id, venv and directory and no `container_owner` still share an id; documented in docs/PLUGIN-SDK.md). Real podman check added to
    `tests/container_backend_smoke.sh` (the sweep removes this owner's container, leaves another owner's; passes). (2) A failed `podman rm -f`
    (now with `--ignore`) is retried 3 times, 1 s apart, each failure logged as a warning, and a final error names the command to run by hand.
    (3) Hour-of-week baseline on DST days: the repeated hour (fall back) counts its first pass only, so a cell holds one hour, not two; an hour
    that does not exist (spring forward) leaves that day out of that cell's median instead of counting a 0 (a cell below `min_days` is None).
    Tests for both days in `tests/test_pipeline.py`. One-year summary 0.84 s median of 5 (`scripts/bench_summary.py --days 365`, load 2).
  - [ ] Unverified, not fixed: `read_paths` may name any directory, including one with a unix socket (the operator's config, not the plugin's).
  - [x] Dashboard zone editor run in a browser (2026-12-17, Playwright 1.66 with Chromium in a scratch virtualenv outside the repo; API on
    localhost with a 3-day simulated database, a camera "n/cam" with its zones, `SW_VIEWER_USER`/`SW_VIEWER_PASSWORD` set). Before any change:
    64 passed, 0 failed (the editor and the existing overlay checks all passed; the first run failed only because the data had no camera zones).
    Reading the code found three real faults, fixed: `previewGen` was taken after the fetch resolved (two overlapping refreshes: the older answer
    arriving last won); a failed request (network) kept the old frame behind the editor, and so did a frame that cannot be decoded; a click on a
    map with no size gave `NaN` corners. New checks in `tests/dashboard_smoke.py` (`preview_editor`): overlapping refreshes, failed request,
    undrawable frame, no-size map, draw and save by the settings push (answered by the test, nothing written), reload, the masked zone never
    shown (`SW_MASKED_ZONE`, else not run), frame and blob dropped on sign-out. With the fixes: 77 passed, 0 failed (a review found the overlap check read only the map's viewBox, so deleting `if (gen !== previewGen) return;` still passed; it now also checks the visible `#preview` image is the newer frame, and that mutation fails it: 76 passed, 1 failed). Each fix broken on purpose
    in `app.js`: the generation taken after the fetch fails the overlap check; no catch around the fetch fails "no stale frame after a failed
    request" (and "no script errors"); no drop on an undrawable frame fails its check; no size guard fails the no-size check (1 corner);
    sign-out without revoking the frame fails the sign-out check (`alive`). The masked-zone check was not broken on purpose (no code of the
    page to break: the server never reports a masked zone). One trial each; the 10 s refresh timer can add a third held preview, which the
    check allows. Not measured: a real camera frame, more than one camera (the overlay is offered for one), other browsers.
    PostgreSQL and the one-year summary on PostgreSQL remain unmeasured.
- [x] W1 Needs-attention panel (research/MARKET-AND-UX.md section 4; health-ops-1, -2, onboarding-6, rf-and-fleet-3), on branch
  `feature/w1-needs-attention`, 2026-12-17, synthetic data only, no hardware. Closed cause list (11 codes, `ATTENTION_CAUSES`, ADR-0018,
  docs/EVENT-SCHEMA.md), fixed text per cause, stable ids, debounce (raise after it lasts, clear after 10 min), node suppression with a
  count, `GET /api/attention` (viewer), admin ignore/unignore (audited, stored, ends when the cause clears), a panel at the top of
  Overview, operator table in docs/DEPLOYMENT.md. Verified by: `tests/test_attention.py` (30 tests: every cause, debounce, flapping,
  suppression, ignore and its expiry, restart, no event text in output, docs list every cause) and `tests/test_attention_api.py` (session,
  viewer reads, viewer/operator refused, anti-forgery header, audit chain, new app on the same database); `tests/dashboard_smoke.py` in a
  browser (Chromium via Playwright, API on localhost with simulated data, admin and viewer): 91 passed, 0 failed, including the new
  checks (real answer shown; made-up answers: all clear, grouped by node, markup stays text, one fix step per item, suppressed count,
  no ignore button for a viewer, ignore and stop ignoring by keyboard with the anti-forgery header, sign-out leaves nothing). Broken on
  purpose: ignore button for every role fails 3 checks; `innerHTML` for the text fails 3. Cost on a synthetic year (951,920 events,
  `scripts/bench_summary.py --days 365`): `/api/attention` median 0.012 s of 5, with one failed sensor 0.005 s; the one-year summary
  0.865 s median of 5 (load 2 to 3). Not done: notifications (the list is pull only), a per-node health card and first-run checklist
  (onboarding-6's second half), `clock_suspect` from a node's own clock offset (only core's deferral is used), no check on real hardware
  or on PostgreSQL (tables added to its schema, not run), and times and the backlog limit are choices, not tuned.
  Review fixes, 2026-12-17 (each with a test that failed first): a node that reports again no longer shows `node_offline` nor
  counts its sensors as suppressed during the clear hold; flap rule (bad time inside an episode, ok gaps under 5 min do not end it)
  so a sensor bad 240 s in every 300 s is one raised issue, a lone blip is not; one time base (`attention.reference`) for raising,
  expiring and ignoring, audit stays on the wall clock; a seen node stays offline when silent past 7 days or when its
  `node.status` or all events were pruned (`nodes_seen` agrees); the panel redraws when `nodes_seen` or status changes. Not done:
  an admin "forget node" action (ignore for up to 168 h is the only acknowledgement). `tests/dashboard_smoke.py`: 102 passed,
  0 failed (its attention checks now wait for the answer; a stale expectation of "All clear" after ignoring the only item
  was corrected); `pytest tests` 754 passed, 11 skipped; ruff clean.
  Absence is never recovery, 2026-12-17 (four confirmed bugs, tests failed first: tests/test_attention_resume.py): T1 a gap in
  core (restart, suspend, clock step) while a node was already offline put its `node_offline` into the clear hold, hid it, and
  showed the wrong cause then a false all-clear; T2 a core clock step back kept a resolved issue on the list for the step plus the
  hold, and an ignore expired late by the step; F1 after downtime a node dead for days read "Nothing is currently flagged" for
  15 minutes; F2 nodes silenced together by a broker or ingest fault were each told to check their power. Fix is structural, not
  four patches: rules 1 to 5 in the `attention.py` docstring. A silence item (`node_offline`, `no_data`, `ingest_silent`) and
  `node_conflict` remember a witness (the arrival and its event id, in `settings`) and `_plan` never moves one towards
  clearing until something arrived after it; a step of core's clock moves the stored times (back: all of them; a forward
  gap: the clear holds only); new `checking` state (`status`, `checking{nodes, until, text}`) after core resumes, until every
  node has reported or a full window was observed; new cause `ingest_silent`, one item for at least 2 nodes (and half the live
  nodes) silent within 5 minutes, the nodes hidden under it with a count. Fuzz: reference rewritten from the principle, five
  nodes, scenario families (outages, core away 7 min to 2 days, clock steps both ways 1 min to 2 days), World invariants that do
  not use the reference; `scripts/attention_mutants.py` has 20 new mutants (each fails by a wrong answer, not a crash).
  Not done: core's own broker connection state is not recorded, so a broker that is down while one node talked is a node item
  (its fix step names the broker and core when it is the only node known; a bare `OSError` is `adapter_error`; several nodes
  deferred at once give `server_clock`, core's clock behind);
  `clock_suspect` and `push_refused` still end by aging (their evidence is core's own audit and commands).
  Time-base fixes, 2026-12-17 (tests failed first): order is arrival at core (`rowid`), durations are on core's receipt clock, and
  no event timestamp is read in `attention.py` (a node clock stepping back hid a failing sensor, kept a recovered one failed, or showed a
  live node offline); a far-ahead node clock stays `clock_suspect` (its stored `node_offline` is merged into it, tested at t=60, 1200,
  3000); a node never stored but deferred is listed; retention keeps the sensor and backlog items of a node whose events were all
  pruned; ignore expiry compared as times, not text. `tests/test_attention_fuzz.py`: 300 seeded scenarios against an independent
  reference, 3000 tried once; `scripts/attention_mutants.py` shows it fails for each of 10 broken variants. Limit: a health report
  older than 7 days from an unlisted sensor is not a sign of life for its node (statuses are).
  Review fixes, 2026-12-17 (tests failed first, fuzz extended): retention counts `sensor.health` and `node.status` from receipt
  (a node stamping 1970 vanished from the list); a gap in core (restart after downtime, clock step of 5 min or more either way,
  receipts ahead of `now`) restarts silence at the gap (`settings` row `attention_alive`), so it invents no `node_offline` or
  `no_data`; a production core's list is always on the wall clock (a core clock that was ahead and corrected no longer hides dead
  nodes), only a lab core follows receipts; the `push_refused` fix follows the stored reason (`PUSH_FIX`). The fuzz now has stamps
  from 1970, core away, clock ahead, refused commands and the real retention sweep; `scripts/attention_mutants.py` has 8 new mutants.
  Not done: a sweep right after core was away for longer than retention can remove a silent node unseen. The no_data rows of a sensor
  that really went quiet still show for their 10-minute clear hold after it reports (by design, as for every cause).
  Time facts and the server item across a gap, 2026-12-18 (two confirmed bugs, tests failed first): T1 a step back of core's clock
  left `clock_suspect` standing for the length of the step after a node lost power (and kept a refused command in its 24 h window
  just as long), because the deferral record's and the command's own times were read and `_age` clamped a future time to zero;
  F1 three nodes silent together read as one server item when the list ran every 30 s but as three "check the power" items when
  core first looked two hours later. Structural fix: every time the list keeps or reads is in one table in the `attention.py`
  docstring; the list takes its own copy of the two foreign times (`_import_stamps`) and the only mover is `_rebase`; `_age` is the
  one age function and treats a stored time that is still ahead as unknown (infinitely old), not as now; rule 5 groups nodes silent
  before a gap by their real last arrivals, so the same silence gives the same answer. Fuzz family 5 steps core's clock in the middle
  of every fault (power lost, a far-ahead node clock, the broker down, a backlog, a refused command, an ignore, retention, a restart,
  a step before the list saw a record); 3000 scenarios pass; 12 new mutants (one per time fact, plus the grouping), all caught.
  Not done: retention that empties the events restarts the row numbers and a deferral record can then stand one clock window too
  long; `node_conflict` receipts ahead of `now` are left out after a step back (a raised conflict stands, rule 2).
- [x] W2 simulated-first first run and learning-progress card (research/MARKET-AND-UX.md section 4; onboarding-5, analytics-alerts-3), 2026-12-17.
  Built: `python -m signalweave_edge.firstrun init|status|use` (all-simulated config; one-step switch of a sensor keeping its id);
  `source=all|real|simulated` on `/api/summary` and `/api/progress` (before this the summary added simulated and real arrivals together
  without saying so); `/api/first-run`, a `synthetic` flag in `/api/sensors`, `provenance` in `/api/summary` and `/api/rf`;
  `signalweave_analytics.learning_progress`; dashboard badges, banner, source choice and progress card. Two new `sensor.adapter` metadata keys (`vision_events`, `vehicle_events`; booleans, in privacy.py and EVENT-SCHEMA.md), tested in `tests/test_analytics_and_limits.py`; no new event type.
  Verified by tests: `tests/test_first_run.py` (profile loads, all adapters synthetic, switch keeps the other blocks and comments, refusals
  leave the file alone), `tests/test_progress.py` (empty, one of three, ready, gaps, quiet day, spring-forward and fall-back dates, a missing hour,
  rain), `tests/test_first_run_api.py` (empty, simulated, mixed, a switched sensor, a silent one, roles, bad parameters). In a browser
  (Playwright 1.66 with Chromium in a scratch virtualenv, API on localhost with the 3-day simulated database plus a real sensor and a simulated
  one reporting now; admin and viewer accounts): 122 passed, 0 failed on mixed data (`tests/dashboard_smoke.py`, `first_run`), 112 passed, 0 failed on
  simulated-only data; the empty state looked at by hand (the old checks need data). Each broken on purpose in `app.js`: banner removable by a
  click fails "clicking it or pressing Escape does not remove it" (2 failed); no badges fails 7 checks; Activity ignoring `source` fails "it starts
  on real data"; no `aria-label` on the progress bars fails its check; the server summary ignoring `source` fails 2 API tests. The first browser
  run found a real fault, fixed: `display:flex` on the source line overrode `hidden`. Not measured: a real node going through the commands,
  other browsers, a screen reader, a Pi. `pi_quickstart.py` still writes its own config (not switched to `firstrun`).
- [x] W3 server `init` command and read-only preflight (research/MARKET-AND-UX.md section 4; onboarding-1, health-ops-9, rf-and-fleet-8 preflight part,
  camera-setup-9), 2026-12-18. Built: `scripts/signalweave_init.py` (`--check`, `--json`, `--node`, `--host`, `--no-start`, `--reset-admin`,
  `--reissue-certs`; docs/DEPLOYMENT.md "Quick start"); it reuses `scripts/init_secrets.py` and `compose.secure.yml` (no second secrets
  scheme). Two small changes to `init_secrets.py`: a file with unchanged content and mode is not rewritten (so a second run changes nothing,
  not even a time stamp), and `ca.srl` is made 0600. No ADR: secrets stay where they were.
  Verified by tests: `tests/test_server_init.py` (every check with a faked probe, including not-checked cases; JSON schema and closed ids;
  no environment text in the JSON; preflight leaves the tree and `os.environ` unchanged and creates no directory; second run byte- and
  time-identical with no new secret; a partial run completed; permissions; the password only on standard input, never in argv, env, files, the
  settings file or the output of a second run; no account made when standard output is not a terminal; `--reset-admin` and
  `--reissue-certs` only on request; an unknown admin state never creates or replaces an account).
  Verified by running (rootless podman, amd64, ports 28901/28902, project `sw-w3-init`, torn down after): first run built the image,
  started the stack and printed the credential on a pseudo-terminal; login over TLS with it returned 200 as admin and a wrong password 401;
  the password was in no container log and no file; a second run printed no secret and left every file's hash and time unchanged;
  `--reset-admin` made a password that logs in while the old one gives 401. `tests/compose_secure_smoke.sh` PASS and `tests/compose_smoke.sh`
  PASS after the `init_secrets.py` change (run one at a time).
  Not verified: Docker, arm64, a host without a LAN address, a real camera (the frame-rate probe is only run with a fake; OpenCV is not
  installed here), NTP wording on non-systemd hosts, a Pi joining with the printed files. Limits: the files inside `secrets/` other than
  `ca.key`, `ca.srl` and `clients.json` stay world-readable inside the 0700 directory (rootless container user ids; unchanged); the
  `--reset-admin` hint does not repeat `--project` or `--secrets`; the `camera_fps` thresholds are our own; the node-conflict check sees
  only accounts and, with `--core-db`, a database file readable on the same host.
- [x] W5 zone presets and walk test (research/MARKET-AND-UX.md section 4; camera-setup-4, camera-setup-1; -7 only as the walk
  test's per-zone wording), 2026-12-18, on branch `feature/w5-zone-walk`. Experimental setup aid, synthetic events only, no real camera.
  Built: closed preset list (Driveway, Porch, Yard, Street edge, Gate; `signalweave_events/zone_presets.py`, `GET /api/zones/presets`) that
  the zone editor places as the corners being drawn, then the operator adjusts (undo, clear, click) before adding. Walk test
  (`signalweave_core/walktest.py`, `GET/POST /api/walktests`, `POST .../stop`; admin starts, operators read, audit `walktest.started/stopped`):
  5 minutes, per zone "Seen" (count, at most 999) or "Not seen yet" from the camera's own `vision.*` events; a zone left empty gets the
  `no_data` needs-attention text when every zone is empty, else a fixed zone/walk sentence; events stamped over 2 min before the start (replays) are not counted (no new cause, no event type, no key; nothing is raised on the panel). No image, face, track or
  identity stored or returned; masked zones are never reported so never listed. No accuracy claim anywhere.
  Time: events belong to a test by arrival order and core's receipt clock, never a node's timestamp; the test length uses `attention._age`
  (core clock back step or long downtime reads as finished). Verified by: `tests/test_walktest.py` (9; two mutations of the
  masked-zone filter and the arrival rule each fail it), and in a browser (Playwright, 30-day simulated database, admin and viewer): 13 new checks (15 with the real start and stop) in
  `tests/dashboard_smoke.py` (176 passed, 0 failed, 3 not run: the two masked-zone checks, since `neighbor_masked` is not in the simulated
  report, and the real start/stop, which needs SW_WRITE_TESTS=1 and passed in a separate run); four dashboard/API mutations each fail a check.
  Also: the two stale-frame checks of the preview editor used a fixed 800 ms wait that failed on the base branch with 30 days of data;
  they now wait for the refresh. Left: a real camera walk (record in HARDWARE-BENCHMARKS.md before any claim); moving a corner by
  dragging (adjusting is undo and click); PostgreSQL run (the state is one `settings` row and `rowid`).

- [x] W4 maintenance and off-by-hand mode (research/MARKET-AND-UX.md section 4; health-ops-5, shutdown-marker part not built), 2026-12-18,
  on branch `feature/w4-maintenance`, synthetic data only, no hardware. An admin puts a node (whole) or one sensor in maintenance for 15 to
  1440 minutes (default 240; judgement, not measured; ADR-0019): the panel lists it as "In maintenance until <time>" with a count of what it
  holds back, the items leave the list, and the node is not counted toward `ingest_silent` or "checking". It is a view over the stored issues,
  so ending it (time or admin) shows what still stands at once with its true start. Never held back: `node_conflict`, `clock_suspect`,
  `server_clock`, `ingest_silent`. Not "ignore" (docs/DEPLOYMENT.md). Table `attention_maintenance` (SQLite and PostgreSQL schema; PostgreSQL
  not run), API `GET/POST /api/attention/maintenance`, `POST .../end` (admin to set, viewer reads), audit `attention.maintenance_started/ended`,
  dashboard control and rows. The end time is in the `attention.py` time table and `_rebase`.
  Verified by: `tests/test_attention_maintenance.py` (10), the API test in `tests/test_attention_api.py`, the fuzz model (maintenance
  started, ended and expired in every family; `tests/test_attention_fuzz.py`, 360 scenarios), 8 new mutants in `scripts/attention_mutants.py`
  (each caught, run with SW_FUZZ_SCENARIOS=240 to 360), and 12 smoke checks in `tests/dashboard_smoke.py` (seven of them fail when the
  dashboard is broken on purpose). Left: a clean-shutdown marker (`shutdown` key, an event-schema change); the full mutant list was not rerun
  after this change (only the new ones); PostgreSQL run of the new table.

- [x] W8 saved setup profile (research/MARKET-AND-UX.md section 4; onboarding-8), 2026-12-18. Experimental.
  Built: one TOML file with a closed key list (ports, compose stack, LAN names, node ids, retention days, edge node id, which of
  gps/sdr/cam/wx are simulated, real or none), `apps/edge/signalweave_edge/setup_profile.py` (standard library only; loaded by path from
  `scripts/signalweave_init.py`); `--save-profile FILE`, `--profile FILE`, `--stack`, `--retention CATEGORY=DAYS` on init (the old
  `--profile server|full` still works); `python -m signalweave_edge.firstrun save-profile FILE` and `init --profile FILE`. Retention is
  applied to a running stack through core's own `set_retention` (audit-logged as `init`), once. Docs: DEPLOYMENT.md "Saved setup profile".
  Verified by tests: `tests/test_setup_profile.py` (46: round trip and stable bytes, 22 bad files with fixed text that repeats nothing,
  newer version, no secret after a full init (grep over the profile for the admin password, every secrets file's content and key words),
  an import changes no file in `secrets/`, save twice keeps the file, a non-profile file is never replaced, preflight on the profile's
  ports, retention applied once and not without a stack, edge round trip and rerun with `--force` identical). Five mutants broken on purpose
  (unknown keys accepted, newer accepted, foreign file replaced, legacy `--profile full` lost, retention not passed on): all caught after one
  test was added for the last.
  Not done / not verified: a second real server or Pi set up from one profile; retention is not read back from a stack, so a saved profile has
  it only if you gave it; zones and presets are not in the profile (by design); IPv6 names are refused (as in `--host`); a sensor `real` means the
  preset of `use`, so a real camera or radio still needs `--set` by hand; no dashboard part, so no browser smoke run.
- [x] W6 hour-of-week grid, 24-hour digest, outage-aware anomalies (research/MARKET-AND-UX.md section 4; analytics-alerts-2, -1, -5), 2026-12-18,
  branch feature/w6-analytics. Experimental, not checked on real data. Built: `signalweave_analytics.spans` (`Spans`, the one outage rule),
  `outages()` (the stretches `incomplete_days` now derives its days from; behaviour unchanged, checked against a copy of the old code on 60
  random histories), `hour_of_week_baseline(outages=...)` (an outage hour leaves out one cell on one day, not the day; `cell_days`,
  `outage_hours`), `digest.py` (`hour_report`, `build_digest`), `GET /api/digest`, Activity cards "Last 24 hours" and "Typical arrivals by hour
  of week". No new event type or metadata key. Not done, by decision: delivery of the digest (email, push, webhook, MQTT: owner decision,
  4.3), storing it. `/api/progress` still projects `complete_on` from whole-day gaps while its `cells_ready` uses the hour-level baseline.
  Verified: tests/test_digest.py (property tests: 40 random worlds for the hourly report and 25 for the baseline in 6 zones including
  +05:30, -03:30 and southern DST, near spring-forward and fall-back days, against a reference that walks real UTC hours; clock steps back
  and forward; a long downtime; 23- and 25-hour days; the missing and the repeated hour), tests/test_digest_api.py (roles, bad arguments,
  an outage on real data through the API). Mutation checks: 17 mutants of the new code, 15 caught by the tests, 2 equivalent (merging of touching
  stretches, clipping an outage end to now: neither changes any answer). Browser (Playwright, Chromium; API on 28990 with the 30-day simulated database, a real camera with 16 days of history,
  an outage and a quiet hour, admin and viewer accounts): 222 passed, 0 failed, 3 not run (masked zone not set; real walk start needs
  SW_WRITE_TESTS). New checks per account and per source (real, simulated, all): the 7x24 grid with a text and an aria-label in every cell
  (120 cells still learning on the real source), learning cells say so, the digest lines equal the server's, the unusual table equals the
  server's, no incomplete hour is called unusual, one tab stop, arrow keys, edge. Each broken on purpose in a copy of `app.js`: learning cell
  shown as 0, no aria-label, every cell a tab stop (4 failed), digest ignoring the source, a digest line dropped: all five fail the run (3 by
  waiting for the page to match the API until time out). Not measured: a screen reader, other browsers, real data, a Pi.

- [x] W7 privacy surface (research/MARKET-AND-UX.md section 4; privacy-consent-3, -4, -2, -6), 2026-12-18, on branch
  `feature/w7-privacy-surface`, synthetic data only, no hardware. Experimental (ADR-0022). Built: `apps/core/signalweave_core/privacy_surface.py`;
  `GET /api/privacy` (any role: fixed sentences from the real retention days, profile and consent records), `PUT /api/privacy/level`
  (`minimal|standard|extended`, admin, audited as `retention.changed` and `retention.level`, applies at the next sweep, never restores deleted data),
  consent deadlines of 30/90/365 days per known sensor (`POST /api/privacy/consent`, `.../consent/clear`, `GET .../consents` operator; renewal is
  explicit and never switches a sensor on; at the deadline core's loop queues the existing disable command and retries it every 10 minutes until the
  node reports it applied), `POST /api/privacy/forget` (dry run counts and changes nothing, not even the audit log; the confirmed request needs the
  counted number and answers 409 if it moved; time range, sensor and zone; `audit.*` events survive; audit `privacy.forgotten`). Dashboard: a
  statement card on the Overview for every role, "Privacy controls" for admins. Consent clock: wall clock never earlier than the latest time seen,
  which moves only by steps of up to 7 days; expiry is latched.
  Third review round (2026-12-19), each with a test that failed first: (1) the first reading of a new install is now only a
  candidate like a long jump (a second reading in step is needed before a deadline can be set), and a deadline counts from
  the wall-clock reading of the grant, never from a higher stored reading; (2) renewing or clearing a deadline closes a stop
  that is still pending, so it is not published again (a copy the node already holds can still be applied; verified only in
  core, not on a node); (3) core now refuses, at ingest, events from a sensor whose consent has ended (`reject.consent_ended`,
  health/status/adapter/zone/command records excepted), so enforcement no longer depends on the node. Still not
  guaranteed: a wall clock wrong in the same way across two readings (or a glitch of up to 7 days exactly at the grant) moves a
  deadline by that error, because core has no second source of time; data collected before a deadline but delivered after it
  is dropped. The sweep loop only runs with the MQTT ingest (the gate does not need it).
  Fourth review round (2026-12-19), each with a test that failed first: (1) every privacy-surface mutation (consent grant,
  renewal, clear, expiry, the restart and stop notes, retention level, forget) now writes its audit record in the same
  transaction as the change (`CoreService._audit_row`, one commit), and a renewal or clear closes a waiting stop in that
  commit too; a test per mutation makes the audit insert fail (a stand-in, and for forget a real trigger that refuses the
  row) and shows the change did not happen; a source-level check fails if a mutation goes back to `change; commit;
  c.audit(...)` (three such swaps were tried by hand and each failed a test). (2) Lowering the retention level shows what
  the next sweep would delete (`level_preview`, counted by the sweep's own rule, now one shared function) and needs
  `confirm: "level"` and the counted number, like forget (409 if it moved); raising it needs neither; the saved message says
  older data is deleted. Limits: the count is for a sweep run now (later sweeps remove more as data ages); the sweep itself
  still commits its deletion before its own `retention.sweep` record; the consent sweep queues a stop command in its own
  commit before the record that points to it (a crash there is retried by the next sweep). (3) The `#datamsg` timeout at "Deleted" in a SW_WRITE_TESTS run (2026-12-19, found again on the merged tree, three failures of four runs while
  the machine was busy): cause found. `delete_events` ends with `wal_checkpoint(TRUNCATE)` (to scrub the old rows from the log), which waits for
  open readers up to the connection's 10 s busy timeout, and the dashboard's polling keeps readers open; the delete itself was done (the day was
  empty) but its answer came after the smoke's 5 s wait, and the page showed nothing meanwhile. Measured: 0.06 s with no reader, 10 s with a
  reader holding a snapshot (the delete still went through). Fixed: the delete button says "Deleting…" and is disabled while the request runs, and
  the smoke waits 20 s. Not changed: the delete can take up to 10 s under load, by design of the checkpoint. Write-mode smoke after the fix, under
  the load of a full pytest run on a fresh 30-day database: 253 passed, 0 failed (2 not run).
  Checked after this round: ruff clean; full pytest 1621 passed, 11 skipped; `node --check` ok;
  `tests/dashboard_smoke.py` against a 30-day simulated database, read-only 243 passed / 0 failed (3 not run) and with
  SW_WRITE_TESTS=1, SW_CORE_DB and SW_CORE_PYTHON 253 passed / 0 failed (2 not run); 3 new smoke checks for the level change,
  and two breaks on purpose each failed them (no confirmation dialog; the saved message without the deletion wording).
  One earlier write run failed in another workstream's advisory panel while two smokes and the test suite ran at once, and
  passed when run alone.
  Verified by: `tests/test_privacy_surface.py` (20: levels, statement, grant/expire/renew/clear, retry spacing, clock set back, small step back, a
  ten-year forward step then restore, months of downtime, UTC across a DST date, dry run changes nothing, range/sensor/zone deletion, audit chain, stale
  count, rollups) and `tests/test_privacy_surface_api.py` (9: roles, anti-forgery header, dry run then confirm, 409, validation, consent routes);
  17 smoke checks in `tests/dashboard_smoke.py` (`privacy_panel`; four broken on purpose and each failed: no reset of Forget on input, no counted
  number sent, innerHTML, wrong level; the viewer check failed once admin hiding was removed).
  Not done / not verified: privacy-consent-5 and -7 (owner decision); a real node stopping on expiry (only the command is checked, not an edge);
  the "24 h counts timeline" and "pause all" of privacy-consent-3; PostgreSQL run of the new code (it uses only the `settings` table and
  existing statements); `tests/dashboard_smoke.py` still has one failure that is also on the base branch in this environment ("preview editor: saving
  pushes the new zone with the old ones").

- [x] W9 per-node push results and revert (research/MARKET-AND-UX.md health-ops-6; ADR-0020), 2026-12-18, on branch
  `feature/w9-push-results`, synthetic data only, no hardware. Admin shows each node's newest settings change as Applied, Refused by the
  node (with its closed reason), No answer yet or Timed out (`GET /api/pushes`, `result`/`result_text` in `/api/commands`; no new event
  key: the words are `PUSH_RESULTS`). An admin can revert an applied push (`POST /api/nodes/{node}/settings/revert`): a NEW command with
  its own sequence number, expiry and signature carrying the value the node reported before (kept in `node_command_meta`, no migration), audited
  (`reverts`); refused with a fixed reason when not applied, already reverted, superseded by a newer change to the same sensors, or the
  earlier value was unknown. A node that did not apply shows through the existing `push_refused` item only; an offline node shows No answer
  yet then Timed out and raises nothing. Verified by: `tests/test_push_results.py` (19: offline node, partial application, refusal,
  stale/double/superseded revert, roles, audit chain, a node round trip where the replayed old command is refused, retention; three
  mutations of the revert checks each fail it), and in a browser (Playwright, 30-day simulated database, admin and viewer): 4 new checks in
  `tests/dashboard_smoke.py` (an applied push is seeded straight into the database with SW_CORE_DB and SW_CORE_PYTHON, since no node is
  connected), 186 passed, 0 failed, 2 not run; breaking the Revert button, a result word or the "not applied" check each fails a check.
  Not done: reverting more than one change at once; automatic revert when a node looks unhealthy (an admin chooses); a revert of zones
  for a camera that had none; PostgreSQL run (the new table is in both schemas but only SQLite ran); the two-host scripts.

- [x] W11 operations extras (research/MARKET-AND-UX.md analytics-alerts-7, -8, rf-and-fleet-5, health-ops-3; ADR-0051), 2026-12-18, on branch
  `feature/w11-ops-extras`, synthetic or generated data only, no hardware, EXPERIMENTAL where marked. Built: (1) `/metrics` has fixed-name
  needs-attention, maintenance, learning-progress, advisory and (experimental) RF-unusual lines, labelled by node and cause only, closed lists;
  (2) the Home Assistant bundle adds four numbers and a `Needs attention` problem sensor (MQTT discovery on the local broker, no cloud);
  (3) baseline drift (experimental): `ADVISORY_CAUSES` (new, apart from the attention causes) with `baseline_drift`, a fixed-text advisory beside the
  list in `GET /api/attention` and the dashboard ("Worth a look"); (4) a learned RF baseline (experimental, `GET /api/rf/baseline`, from stored
  `rf.band_power` summaries only, UTC hours, no hardware claim); (5) an edge loop guard (`restart_guard.py`: back-off from the third unclean start
  in 30 minutes, reported as `restarts_recent`/`restart_backoff_s` in `node.status` and as the `restart_loop` advisory), exit status 78 for an
  unusable configuration with `RestartPreventExitStatus=78` in the example unit, and a fix found on the way: an isolated plugin that failed a
  sandbox check was spawned again every `restart_after_s`; it is now refused until the edge restarts.
  Verified by: `tests/test_ops_extras.py`, `tests/test_ops_extras_api.py`, `tests/test_restart_guard.py` and two tests in
  `tests/test_isolated_plugins.py` (one fails when the latch is removed); in a browser (Playwright, 30-day simulated database, admin and
  viewer): 8 new checks in `tests/dashboard_smoke.py` (advisories are made up by the test: a real restart loop is not seeded), 184 passed,
  0 failed, 3 not run (the masked-zone checks; with SW_MASKED_ZONE set against this database one existing editor check fails because that
  database's camera also has an unmasked zone, as the check's own comment says); breaking the advisory text (innerHTML) fails 2 checks and
  hiding the section fails the run.
  Not done / skipped: a digest metric and any digest (needs the notification delivery owner decision); the drift and RF thresholds were not
  tuned on real data and the RF baseline never saw a real radio; HA checked against the discovery format, not a running Home Assistant; no
  per-hour drift or automatic baseline reset; "what can I see" diagnostic and 24 h sensor strip (health-ops-8) not built; bounded restarts of a
  failed adapter inside the edge (health-ops-3 asks for restart of an adapter) was not added: the loop guard covers the process, a refused
  plugin stays refused, an ordinary plugin already restarts after `restart_after_s`; real-hardware behaviour of any restart needs a measurement.
  Review round 2 (2026-12-19), merged integration/auto (W11's ADR renumbered 0022; W10 keeps 0021). Two findings fixed, each with a test that
  failed first: (F1) the Overview no longer says the green "Nothing is currently flagged." above a "Worth a look" advisory, it says "No problem is
  flagged, but there are advisories below." (two smoke checks, admin and viewer; with the fix removed both fail, 203 passed 2 failed); (F2) the
  three "is anything standing" signals now agree: Home Assistant `Needs attention` is on for a problem, warning or advisory and has an
  `Advisories (worth a look)` number (HA now computes the drift advisory itself, same function, 5 min keep), Prometheus
  `signalweave_attention_status` has a state `advisory` that replaces `clear`/`ignored` while one stands (never `checking`/`attention`). Design
  choice, in ADR-0051: an advisory is not a problem but no summary may say clear beside one. A restart loop on a node now turns the HA problem
  sensor on, which it did not before. Checked: 1473 passed, 11 skipped in the full suite; smoke 205 passed, 0 failed, 3 not run (masked-zone) on a
  fresh 30-day simulated database; HA still checked against the discovery format only, not a running Home Assistant.
- [x] W10 live detection overlay and suggested zones (research/MARKET-AND-UX.md section 4; camera-setup-5, camera-setup-3; ADR-0021), 2026-12-18,
  on branch `feature/w10-overlay-zones`. EXPERIMENTAL; simulated tracks only, no real camera, labelled "experimental, a suggestion, check it".
  Deviation from the plan, on purpose: stored `vision.*` events hold no position (zone, random track id, direction, dwell only), so the
  suggestions are NOT computed from "the stored tracks of the last N days". The camera adapter instead keeps coarse counts in memory (hourly
  buckets, 16x12 grid of confirmed-track starts, stops and standing-still seconds, at most 72 h, lost on restart) and, with `preview_path` set,
  writes them with the latest boxes to a sidecar `<preview_path>.tracks.json` (replaced atomically, 0640, removed when the camera closes or
  stops). Nothing new in the event store, no event type or key, no cache in core. Built: `coverage.py` (grid, masks, clock), sidecar in
  `camera.py`, `signalweave_core/suggest.py` (heuristic, fixed text, at most 3 rectangles), `GET /api/preview/detections` and
  `GET /api/zones/suggestions` (operators, behind the preview's freshness guard, sidecar treated as untrusted input), zone editor options
  (boxes off by default; "Suggest zones", Accept into the editor or Discard; text set with `textContent`). Masks: boxes touching a mask are left
  out and cells under a mask count nothing. Docs: DEPLOYMENT.md, PRIVACY.md (data inventory), EVENT-SCHEMA.md, ADR-0021.
  Time: one clock (the `now` the adapter is given); a back step starts a new bucket, a long gap drops old ones, window bounded by age.
  Verified by: `tests/test_overlay_zones.py` (24: grid from simulated tracks walked through the real tracker, planted gate and door found,
  a reference implementation (union-find) agrees with the heuristic on 300 random grids, masks, sidecar contents and removal, clock step
  and 5-day gap, route guards, junk sidecars, closed class list); 11 mutations of the adapter, routes and heuristic each fail it (one
  needed a new test); and in a browser (Playwright, 30-day simulated database, admin and viewer): 21 new checks in `tests/dashboard_smoke.py`
  with a made-up frame, boxes and suggestions, 197 passed, 0 failed, 3 not run; 7 dashboard mutations each fail a check (see the round's report).
  Not measured / not done: any real camera or frame; whether the cell size, thresholds (25 % hot, 10 % share, half-frame limit, 72 h) suit a
  real scene (guesses, checked only on synthetic tracks); more than one camera (`/api/preview` is one frame, so both are offered for one);
  survival of counts across a restart (they are lost); static-object ignore areas (camera-setup-3's second half) and the plan's 5-minute grid
  cadence; the overlay lags by the preview period (about 2 s on the edge, 10 s in the page).

- [x] W6 follow-up: digest and 7x24 grid no longer claim zeros from a motion-only camera, 2026-12-19. Review finding F1 (the digest and
  the baseline ignored `needs_detector`). Now `/api/digest` and `/api/summary` carry `needs_detector` (same rule as `/api/progress`,
  per source); the digest is `not_measured_digest` (arrivals and dwell null, hours `not_measured`, one fixed sentence), the grid has
  `measured: false` with null cells shown as `n/a`, unusual days are empty. Tests written first (3 failed, then passed):
  tests/test_first_run_api.py (motion-only, vehicle-capable unchanged, follows the source). Browser: a real motion-only camera database
  on its own API (168 cells `n/a`, aria-labels, no "Arrivals: 0"), and the smoke has a check for it that runs only on such data. Not
  verified: a real camera that is switched from motion to a detector midway (history from before the switch stays 0 in the daily data).
- [x] Route and role matrix: `tests/test_route_roles.py` lists every route with its minimum role (anonymous, viewer, operator, admin) and fails
  when a route is missing from the table or a table entry has no route; each route is called as each role (401/403 where the table says so,
  never 500), every state-changing route without the `X-SignalWeave` header, login rate limit, `/metrics` token, session flags and server-side
  logout, demotion at once, security headers on error replies, no stack trace/path in error bodies. Found and fixed: a lone surrogate in a JSON
  string (`"\ud800"`, legal JSON) made `/api/login` (unauthenticated), `/api/attention/unignore` and `/api/attention/maintenance/end` answer 500
  (UnicodeEncodeError); now a 422. Tests failed first (3 failed, then passed). No role in the table disagrees with docs/DEPLOYMENT.md.

- [x] Time audit across features (hv-time), 2026-12-19. Seeded cross-feature fuzz `tests/test_time_cross_feature.py` (core clock steps
  back and forward, jumps onto clock changes of New York, London, Sydney, Kolkata, St John's and UTC, applied together to attention and
  maintenance, consent clock and sweep, retention levels and sweep, walk tests, push commands and results, the edge restart guard, the
  digest, the 7x24 baseline and learning progress; invariants are written in the test, not taken from the code). Found and fixed, each
  with a test that failed first: a waiting command was not republished after core's clock stepped back (`due_commands`); `stale` of
  `node_status` and `sensor_status` was judged by the node's own timestamp (a node with a slow clock was always stale), now by receipt;
  lab consent purge compared ISO text (a `now` in another zone purged early or kept an expired participant); init did not look at the
  end date of kept certificates. Not changed, not confirmed as defects: see the round's report (session lifetime and login lockout on the
  wall clock, a pending command's expiry is not rebased, retention after a clock set far forward).
- [x] Mutation check of the W4-W11 modules (2026-12-19): `scripts/mutants_new_modules.py` changes each of 12 modules one place at a time
  (1411 mutants: a flipped comparison, an off-by-one, a dropped call such as an audit, a skipped guard, swapped neighbours, an early return,
  a widened clamp; found in the syntax tree, run on a copy per worker, 10 to 12 min on a busy 20-core machine, `--original-tests` gives the
  "before" figure). Kill rate before and after the new `tests/test_gaps_*.py` (equivalent mutants left out): restart guard 78% to 100%,
  daily digest 77 to 100, baseline 50 to 100, drift 78 to 100, RF baseline 58 to 100, suggested zones 81 to 100, walk test 71 to 100,
  privacy surface 79 to 100, push results/revert 84 to 100, maintenance 81 to 98, setup profile 88 to 100, init profile code 76 to 100;
  all 1360 non-equivalent mutants 77.5% to 99.9%. 51 survivors are explained in the script (equivalent: the same condition tested twice in
  `baseline_drift`, a default that is never used, two writes of one transaction), 2 are `open` (a node in maintenance whose group also holds a
  `clock_suspect` item: no state reaching it was built). No product defect was found: the weak tests were boundaries (exactly at a limit, one
  second either side), constants, the audit text, cut names (64 characters), the lock taken before a write, and the order of the audit and the
  change. Not run: the dashboard, the browser smoke, anything on PostgreSQL (the mutants run on SQLite).

- [x] Perf H2, dashboard refresh pattern (2026-12-20; `fix/perf-2`). Changed: the first-run banner refreshes every 60 s (was 10 s; every
  tab click still refreshes it); Activity and Radio refresh every 60 s (Overview stays 10 s); the pending-command poll (3 s) reads only
  `/api/commands`, `/api/pushes` and `/api/nodes` and redraws the two command tables (when none is pending any more it draws the whole
  Admin tab as before); the Overview feed asks `/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50` (new, optional
  query parameters, applied after `limit`, labels only) instead of fetching 300 rows (167 KB) to drop the ok ones in the browser. Output
  is identical: `tests/test_perf_golden_events_feed.py` compares the merged feed (admin and viewer) with
  `tests/golden/perf2_overview_feed.json`, recorded from the old 300-row path; it failed before the API change. Not done: (d) the
  privacy/consents "second call" does not exist inside `admin()` (one fetch in `drawPrivacyControls`; only Overview fetches `/api/privacy`
  too, on another tab), so there was nothing to reuse; first-run was not folded into `/api/sensors` (an API contract change; the first-run
  cost itself is H1's).
  Numbers (30-day simulated database, 217 MB, one API process, same machine and session, `nice`, load average about 10 from other
  agents; CPU is the API process's utime+stime from /proc with 10 ms resolution): per request set, 7 alternating repeats, median
  (min to max): health feed old 20 ms CPU / 24.6 ms wall / 166 726 bytes, new 10 ms / 7.4 ms / 2 bytes (the simulation has no non-ok
  health rows; CPU is at the clock's resolution, treat as unproven); full Admin reload (the old 3 s poll) 2480 ms (2410 to 2500), new
  poll 20 ms (20 to 40); first-run 4250 ms (3870 to 4330) per tick; Activity tick (summary 90 d, progress, digest) 590 ms (560 to 650).
  Requests in 65 s with one tab open, in a browser, old app.js (main's, served through a route) against the new one, one run each (a
  count, not a timing): Admin with commands pending 112 requests (12 full reloads of nine calls each; first-run 4) against 64
  (21 polls of three calls, first-run 1); Activity 26 against 4. Server CPU per minute from those counts and the medians above: Admin
  with a pending command about 43 s to about 4 s, Activity about 23 s to about 4.5 s (the first-run call, 4.25 s each, is most of what
  remains and is H1's). Admin with nothing pending has no poll: the saving there is the first-run timer alone (6 to 1 per minute).
  Browser smoke on the 30-day database (admin and viewer, write checks on a throwaway copy): 259 ok, 0 failed, including three new
  checks (the pending poll asks for commands, pushes and nodes; it does not reload storage, adapters, privacy, audit; both tables keep
  their rows; they fail against main's app.js, which reloads all nine endpoints). Weaker than before: "no refresh timer survives
  sign-out" waits 11 s, so it covers the Overview timer only, not the 60 s timers. No SQL or schema was touched (PostgreSQL not run).

- [x] Hotspot H3, Activity analytics (2026-12-20, branch `fix/perf-3`): same output, less work. (1) `CoreService.latest_sensor_adapters` reads the
  newest `sensor.adapter` event of each (node, sensor) in SQL (a window over time, then event id: the order the old Python loop kept) and parses
  those bodies only; `needs_detector`, `/api/adapters`, the privacy statement, the consents view and the node-settings check use it instead of
  parsing all 8,660 descriptions. (2) A covering index `ix_events_type_ts_syn (event_type, ts, synthetic)` (SQLite and PostgreSQL schemas; created
  by `CREATE INDEX IF NOT EXISTS` when an existing database is opened: 0.6 to 1.7 s and about 34 MB on 655,520 events) answers the provenance
  counts from the index (the weather count no longer reads the table row of each of about 130k rows). The older `ix_events_type_ts` is now a
  prefix of it and was left in place. Golden test `tests/test_perf_golden_activity.py` (15 routes, recorded from main before the change,
  identical after, on SQLite and PostgreSQL 16) and `tests/test_perf_h3.py`. Measured on a 90-day simulated database (655,520 events), through
  the test client, a fresh process per sample, main and this branch alternating, 8 rounds, `nice`, a 20-core machine at load 10 to 15 (so the
  spread is wide); median [min-max] ms, cold process / second call: summary 90 d 725 [653-952] to 420 [368-815] / 716 to 462 (35 to 42% faster);
  progress 90 d 584 to 390 / 575 to 361 (33 to 37%); digest 317 to 230 / 317 to 240 (24 to 27%); summary 1 d 160 to 91 / 139 to 91 (35 to 43%);
  `/api/privacy/consents` 123 to 43 / 87 to 45 (48 to 65%); `/api/privacy` 85 to 39 / 106 to 40 (54 to 62%). In process, 9 alternating runs: the
  descriptions read 228 [120-265] to 60 [36-75] ms; the weather counts 342 [204-411] to 58 [29-70] ms. Not done, and why: a cache of parsed
  timestamps (measured about 11% CPU on the summary, within the noise, so dropped); folding the progress card into `/api/summary` (changes the
  dashboard and the response, which the smoke test must cover; summary and progress still compute the analysis twice); a sharing of one
  `analysis()` between requests (a time-dependent cache). Found, not fixed: `sensor_status` took 10 s on this database (`/api/adapters` 8 to 10 s
  before and after this change; the first-run `/api/sensors` uses it too), probably a query plan on a database that was never analysed: check
  on a real one. Not measured: the plan of the new index on PostgreSQL at scale.

- [x] Perf H4, the health queries of the needs-attention list (2026-12-20, branch fix/perf-4): `_bad_sensors` and `_sensors` read one
  index seek per sensor (`ix_events_health`, nodes by `_nodes`, sensors by `sensor_id>?` hops) in place of a scan of every health report.
  `_sensors` tests the newest report of a sensor and looks at the others only when that one is older than the window (a quiet sensor, or
  core's clock stepped back), so the result is the same set. Measured A/B, alternating, 8 repeats, 90-day simulated database (650 MB),
  nice, machine load average about 10 (other agents running), median (range): `_bad_sensors` 143 ms (135 to 206) to 0.1 ms (0.1 to 0.2);
  `_sensors` 97 ms (90 to 122) to 0.1 ms; `Attention.report` 238 ms (230 to 328) to 2.2 ms (2.0 to 4.0). Output identical: the full report
  and both queries hash equal on that database, and `tests/test_perf_golden_attention.py` compares them with JSON recorded from main on
  seeded data (clock step back, quiet sensors, recovered ones). Ran on PostgreSQL 16 (attention, first-run and golden tests: 162 passed).
  Not done (see the round's report): the settings write on each GET (it moves the gap-detection clock; needs an owner decision), a
  background warm-up of the slow checks (first request about 550 ms, a one-off per 5 minutes), the attention mutants (not re-run), the
  90-day figure of the whole `/api/attention` route (only the core part was timed).

- [x] H5 and H6 storage statistics and maintenance (2026-12-20). SQLite on one workstation, identical 30-day
  simulator snapshot (222,530 events), 76e03fd versus this change. Core method wall times in ms, median of five
  for reads and the empty sweep, one destructive pass each in the order shown. No hardware or HTTP latency claim.

  | Operation | Before | After |
  |---|---:|---:|
  | Storage counts | 49.93 | 10.37 |
  | Default retention preview at latest timestamp | 218.41 | 0.41 |
  | Sweep with no expiry | 116.00 | 0.06 |
  | Forget count for the last day | 145.98 | 3.43 |
  | Count and forget 5,982 events | 347.30 | 76.37 |
  | Delete 19 vision events in the preceding day | 2.64 | 0.93 |
  | Expire all remaining 216,529 events | 1868.07 | 428.91 |

  The new indexes took SQLite from 253,284,352 to 269,307,904 bytes. Core builds them at startup. Allow
  extra time and disk space for the first start. Partial sweeps still update indexes and weather buckets per row.
  SQLite checks for survivors under the write lock before clearing both tables together. PostgreSQL keeps
  filtered deletes. Secure deletion, synchronous journal cleanup and audit timing are unchanged. See
  `tests/test_perf_maintenance.py` for pre-change results, competing writers, failure rollback and unknown categories.
- [x] H5/H6 follow-up on 90 synthetic days, seed 1 (654,247 rows), same method as above, with other tests
  running. Storage counts 185 to 39 ms, retention preview 830 to 2.9 ms, empty sweep 425 to 0.13 ms,
  count and forget 5,976 events 1045 to 154 ms, full expiry of 597,383 events 6969 to 1354 ms.
  Database size rose from 743,137,280 to 790,310,912 bytes.
- [x] Large partial deletes (2026-12-22, branch `fix/partial-delete`). `scripts/bench_delete.py` compares two versions of core on copies of one
  seeded 90-day database (654,030 events, 800,092,160 bytes), alternating, with a competing writer. Deleting all types for the last seven
  days (50,868 rows), 78a4267 against the branch, median [min-max]:
  - 11 runs each at load about 75 on 20 cores: CPU 2.271 [2.059-2.393] to 1.678 [1.635-1.809] s, wall 6.889 [4.360-15.884] and
    5.549 [3.063-20.046] s, ingest wait 6.256 [3.700-14.365] and 4.378 [2.857-19.796] s.
  - 7 runs each on the final code at load 67: CPU 2.216 [2.002-2.286] to 1.713 [1.598-1.798] s, wall 5.934 [5.350-10.684] and
    5.834 [2.792-8.696] s, ingest wait 5.208 [4.916-7.281] and 5.102 [2.574-8.231] s.

  So about a quarter less CPU; wall time and ingest wait are inside the noise and no gain is claimed there. An independent review run at load
  about 75 had CPU ranges that touched (2.233 [2.041-2.267] to 1.597 [1.514-2.122] s). Largest WAL about 96 MB in both, median file growth 0.
  CPU that each part adds on the old code (5 runs, a few hundredths of a second are noise): remove trigger 0.28 s, `ix_events_type_ts_syn` 0.23,
  `ix_events_sensor_ts` 0.20, `ix_events_report_expiry` 0.17, `ix_events_expiry` 0.13, `ix_events_sensor` 0.12, `ix_events_type_ts` 0.09,
  `ix_events_received` 0.08, the others about 0. SQLite now corrects the rain rollup with one statement per delete, in the same transaction,
  with a 64 MB page cache; PostgreSQL keeps its trigger. Results are identical (`tests/test_perf_partial_delete.py`, recorded on 78a4267).
- [x] Deleted rows could stay in the WAL unnoticed (2026-12-22): SQLite refuses `wal_checkpoint(TRUNCATE)` at once while another process
  checkpoints, and core ignored the result. Seen on 78a4267 in 1 of 5 benchmark runs (97 MB left), and in 1 of 5 review runs of the first fix,
  whose retries ran out. Range delete and retention sweep now wait for locks and readers up to about 10 s in total, log a warning if the WAL is
  still in use, and go on trying in the background for about an hour while the process runs.
- [ ] Owner: after such a warning the delete is still reported as done. Should the API answer or the audit log say that the rows are still in the WAL?
- [ ] The same ignored result for a consent withdrawal in ingest (`service.py`, `_truncate_wal`). Forget now waits, as delete does.
- [ ] Repeat `scripts/bench_delete.py` on an idle host for wall time and ingest wait. `ix_events_type_ts` and `ix_events_sensor` are prefixes of
  other indexes; dropping them would make deletes cheaper, after checking the query plans that use them (the event history's plan test names
  `ix_events_type_ts`).
- [ ] Owner: SQLite's `secure_delete` can leave copies of deleted ids in rearranged index pages, never a body, before and after this change.
  Counts differ by probe: 101 of 1,300 event ids with ids in sequence (same in both versions); 32 old and 70 new node or sensor keys over 16
  sweeps of 6,000 events in a review; 11 and 11 node ids over 4 similar sweeps. Now stated in ADR-0017 item 10 and docs/PRIVACY.md. Removing
  them would need a VACUUM.
- [ ] Repeat cold HTTP calls. The earlier 655k-event baseline measured storage at 579 ms (1.7 s cold), empty/full sweeps at 1/7.8 s, forget at
  2 to 3 s, delete at 1.6 s and level preview at 1.5 s. Also `/api/summary?days=90` 1.3 s and `/api/progress` 0.7 s (only about 10 to 20% faster
  after H3, under the noise bar for summary). Ingest on a disk that fsyncs each event is about 430 to 550 events/s (CPU-bound about 4 to 5k/s).
  Measured against 30 and 90 days of simulated data on one machine, not on a Pi.
- [x] A reload of the Admin view put the default 30 days back on a consent deadline that was being chosen (2026-12-20; seen as an
  intermittent smoke failure). The chosen days of each row are now restored after the redraw; the smoke check fails without it.

### Recovery (2026-12-22, branch `fix/recovery-drills`)
- [x] A damaged core database lost events silently. A damaged index or table page raises `sqlite3.DatabaseError` itself, which core took for bad
  input: it rejected and acknowledged a valid event it had not stored, and the edge erased the only copy (reproduced at 78a4267).
  `Storage.is_fault` now separates faults of the store from faults of the event; faults are raised and not acknowledged. PostgreSQL had the same
  hole (`InternalError`, XX001/XX002); its classification is tested without a server, not against a damaged one. Unreadable consent records and
  withdrawal notices no longer cause a rejection either. Bad events are still rejected and acknowledged. Tests: tests/test_storage.py.
- [x] Recovery drills: `scripts/recovery_drills.py`, one line per drill with ids offered, acknowledged, stored and missing; exit 1 on a lost
  event. Last run (2026-12-22, all of wave 2 merged): 11 passed, 0 known failures, 0 failed. Synthetic data, temporary files, pipes instead of MQTT.
- [x] Database with a journal beside it: `core_snapshot.py recover` writes one verified file that includes the `-wal`, after a kill or a full disk
  (where even a clean stop leaves it). SQLite drops a damaged journal without a word; the tool checks it and reports INCOMPLETE with exit status 1.
- [x] Accounts snapshot (`core_snapshot.py --accounts`, without sessions and failed sign-ins), report of changes after a snapshot
  (`core_snapshot.py changes`, with `--full` for an admin), and a notice about leftover `.sw-copy-*` directories.
- [x] The edge keeps running when its spool is full, unwritable, unreadable or damaged (ADR-0025, experimental). New events are held in memory (at
  most 5,000 or 16 MB, drops counted), published from there and written back when the file can be used again. The whole file is checked when it is
  opened; one bad row counts as damage. A damaged spool is kept with its journal as `<spool>.damaged-<n>`, mode 0600. Tests:
  `tests/test_storage_faults.py`; drills `edge-spool-full`, `edge-disk-full`, `edge-spool-damaged`.
- [ ] A deletion by type prefix is audited as `prefix: true`, so it cannot be repeated exactly after a restore. Decide whether the audit record may
  keep the prefix.
- [x] Account changes made with the command (added, deleted, password, role, limited, places, unlimited) are in the audit log (`account.*`), if it can
  reach the events database. A restored accounts file is still compared by hand (docs/PI-OPERATIONS.md): an older version records none.
- [x] Accounts, roles and passwords in the dashboard, and one's own password (ADR-0042, experimental): `accounts.py`, `names.py`, `static/people.js`, `tests/test_accounts.py`; the browser part is `manage_accounts` in `tests/dashboard_smoke.py`.
- [ ] The same with a real phone and a screen reader (the window has `aria-describedby` for what a change means; none was tried), and in Firefox.
- [x] After a stolen admin password: `users only-admin NAME` (ADR-0042 (12), docs/DEPLOYMENT.md). Run with the tests' client and a script of four threads, **not inside a container**.
- [ ] The same with real password managers: **none was tried**. The fields say what they are (one's own name, new and present password; "off" for a password that is for somebody else). A manager that ignores "off" could offer to save somebody else's new password as the admin's own.
- [ ] An account that was given a password and never used can wait for ever. Decide whether a given password ends after some days.
- [ ] *Sign out everywhere* by an admin needs the audit log. If the disk is full, only `users add NAME` ends the sessions of somebody else.
- [ ] Accounts limited to places (ADR-0041): sent alerts by place when somebody asks. The saved alerts in the dashboard
  (experimental, read only), API tokens by place (ADR-0033 point 9, experimental), the dialog for the admin and the warning in the zone editor before a given name is used again are
  built. PostgreSQL: tests exist, see the pull request for what was run.
- [ ] Tokens by place: the box **Only some places** was **not tried in a browser** (`tests/dashboard_smoke.py` has no check of it; a Node test with a stand-in for the page checks what it sends), and the warning in the
  zone editor before a name is used again does not name tokens.
- [ ] Dialog for these accounts: a change that the server finishes later than the page's second look (45 s) shows only when the list is loaded
  again. In the zone editor no detection boxes show if the answer with them always takes longer than the next picture (10 s).
- [ ] `needs_detector` in `/api/summary` looks at all cameras, also those that show a viewer no zone. To see it: one camera whose `sensor.adapter`
  says `vehicle_events: false` gives true; add a second one that can tell vehicles and whose zones are masked, and a viewer gets false.
  An account limited to places is told of its own cameras only. Asking only the cameras that show a viewer a zone is wrong: the
  vehicles of a camera with only a line, or without zones, are in their figures (`tests/test_place_limits.py`).
- [ ] `/api/privacy` names a sensor and its node to a viewer once a consent has an end, also if no zone of it is shown. To see it:
  `POST /api/privacy/consent` for a sensor as admin, then `GET /api/privacy` as viewer. Decide whether that is meant.
- [x] Losses at a node are shown to operators and admins as the advisory `events_lost` (and `spool_damaged`), with the number, until 7 days after the
  last loss. The total belongs to the install number, survives an edge restart and starts again on a cloned disk with a new number. Setting core's
  clock while core runs does not change the 7 days. Also in the node diagnostic, the metrics and the Home Assistant count.
- [x] Server storage: the advisory `server_storage` when core or the API cannot write, core not ready meanwhile, no node blamed (nor by the poll of
  saved alerts), recovery without a manual restart; `disk_low` under `SW_DISK_WARN_MB` (default 1024, read at startup); used size, reusable space and
  file size reported apart, so the size warning clears after deleting. A request that fails for the store does not claim that nothing was done, and
  people who are not signed in are not told about the storage.
- [x] Owner decision (2026-12-29): damaged spools that were set aside on a node are deleted after 30 days, because they hold readable events, with
  presence and location, that retention, deletion and withdrawal do not reach. Built, experimental (ADR-0025, `signalweave_edge/aside.py`,
  `tests/test_spool_expiry.py`, temporary files and a simulated clock).
- [ ] The 30 days not tried on a Pi. A node that is off keeps the files longer (at most one day is counted for each start).
- [x] Owner decision (2026-12-29): people who are not signed in are not told that the server's storage has failed, and there is no notice page.
  They read only that this is not available now, as built.
- [ ] A damaged spool journal (`-wal`) beside an intact spool is not noticed: SQLite drops the newest events in it without an error.
- [ ] On Python 3.11 a damaged spool that cannot be renamed can still lose its journal when it is closed. The image uses 3.12, where it does not.
- [ ] Storage faults not tried: PostgreSQL (at most the error classification is tested), a full file system, a containerised server, a Pi.
- [ ] Neither the banners of saved alerts nor their history count advisories, so `server_storage` raises no banner. It shows on the Overview only.
- [ ] Not rehearsed: a full file system (the drill uses a file size limit), killing a core process (the drill copies an open core's files), the
  repeated container restart on a full disk, a containerised server, a Pi.
- Limit: events acknowledged between the last snapshot and the damage cannot be recovered, because the edge erases its copy on the
  acknowledgement. The snapshot interval sets how much that can be.
- Limit: a journal that is gone without a trace cannot be detected. `changes` prints how far the audit source reaches, to compare with when core
  last ran.

### Event history and export (2026-12-22, branch `fix/event-history`)
- [x] Event history: any past day by zone, event, node, sensor and real/simulated, paged without loss or repeats, opened from the arrivals chart, in
  site time or UTC (`/api/history`, `/api/history/choices`, `/api/range`). Viewers get no operator-only type, location, count or filter choice.
  Same answers on SQLite and PostgreSQL (`tests/postgres_run.sh`, 11 passed).
- [x] History queries read only their own time range: every filter combination uses an index that ends in the time, without sorting, and an export or
  a deep page starts at its place in the list. 7, 14 and 28 days (120,960, 241,920 and 483,840 synthetic events, in memory) took 1.9, 3.9 and
  8.1 CPU s. Tests check the query plans and count SQLite steps. Not measured on a Pi or from disk.
- [x] Streamed export as JSONL or CSV of a filtered selection, audited at start (`data.export_started`) and end (`data.exported` with rows and
  `complete`). Spreadsheet formulas neutralised. 100,000 events under a 12 MB Python memory cap in the test (allocations, not process RSS).
- [x] A broken export no longer looks complete: the http middleware ended a failed stream normally; it is now plain ASGI.
- [x] Views have addresses (reload, back, bookmarks), kept when a reload cannot ask who is signed in. Failed loads show the reason, the last good
  load and a retry, and mark old figures; a load that a newer one overtook does not count as a good one.
- [x] Forget: a change of time zone cancels a counted or still running count, and the confirmation names the period, sensor and zone.
- [x] `signalweave_init.py --timezone` and the setup profile key `server.timezone`.
- [ ] Run `--timezone` on a real stack: do the containers restart with the new zone?
- [ ] `GET /api/privacy/consents` writes the consent clock, so a read can fail with "database is locked" when another writer holds the database for
  over 10 s (seen once as a 500 on a heavily loaded host; the cause of that one answer was not established). Since storage faults were merged such an
  error is answered with 503 and "try again in a moment". A failed reading could be skipped instead.
- [ ] `/api/first-run` gives viewers `events_24h` counted over all event types, operator-only ones included. It was there before this work and was
  left alone.
- [ ] A list left open while the newest events are deleted can miss later arrivals (SQLite reuses row numbers); a refresh fixes it.
- [ ] Phone layout of History: each event takes up to seven short lines; a denser row would help on busy days.
- [x] `tests/test_isolated_plugins.py::test_the_lifetime_cpu_cap_kills_a_process` failed now and then on a heavily loaded host (2026-12-22): the poll
  reported "the plugin process is not accepting requests" instead of "exited (-9)", when the process ended between the look at it and the request. The
  next poll now reports the exit; a test does this on purpose. Not run with the container backend.

### Server upkeep (2026-12-22, branch `fix/server-upkeep`)
- [x] Server backup, restore, upgrade and rollback with one command each (`scripts/server_upkeep.py`, experimental). Tested only with rootless podman
  on amd64 and a simulated edge: `tests/server_upkeep_smoke.sh` (24 checks) and `tests/test_server_upkeep.py`. An earlier version of the script and of
  the smoke test (20 checks) also passed starting from an image of 78a4267. PostgreSQL servers and Docker are refused. The container smoke test ran on
  the branch, not on the merged tree.
- [x] Schema marker in core's database (`schema_version`, ADR-0026), SQLite and PostgreSQL. Older code refuses a newer database with one message; an
  unmarked database opens as version 1. The columns `node_id`, `event_id`, `received_at` and `body` of `events` must keep their names and meaning, or
  going back across a schema change stops working.
- [x] The running API reports the version of its image: `/metrics` `signalweave_build_info`, `/api/storage`, and the dashboard under Admin, Storage.
- [x] The restart advice names the unit the Pi installer creates (`signalweave-edge-<node>`, a user unit).
- [x] Found and fixed in review: Ctrl-C, SIGTERM or a lost SSH session while a backup restarted the server left it down. Stopping and starting
  containers is now finished before a signal counts (checked with real signals on podman).
- [x] Found and fixed in review: a check that could not run was taken for an unusable database, and the snapshot replaced good data. Now only a refusal
  by the old version's snapshot tool, or a malformed file, leads to a replacement. The snapshot tool's output is therefore an interface: `Refused:`,
  `INCOMPLETE:` and `Snapshot failed (DatabaseError)` must keep their meaning.
- [x] Found and fixed in review: a rollback that failed before it changed data left the server stopped. It now checks for space first, replaces both
  files in one step, and starts the running version again.
- [x] Found and fixed: podman 5.7.0's build cache ignores a changed build argument for `ENV`, so an image could carry the version of an earlier build. A
  `RUN` between `ARG` and `ENV` prevents it, and `upgrade` checks the result.
- Limit: events that core confirms after a backup are not in it, and the nodes no longer have them. For a planned move, stop the server first.
- Limit: after a rollback across a schema change, settings and pushed zones are those of the backup. Deletions and consent changes made since are
  listed, not repeated.
- Limit: if the old version cannot check the database after a failed upgrade, the server stays stopped (exit status 3) until a person runs the
  `rollback` command it prints.
- [x] Close the gap of a few instructions between the backup and the switch of an upgrade. Signals are only noted by their handlers now and acted on
  between commands, never on the way back. Tested with a signal at every step of backup, upgrade, rollback and restore (faked podman).
- [x] Found and fixed in the third outside review: a signal while an upgrade said that it was going back left the failed version running, with "the server
  is as it was". That sentence is printed only after the containers and the settings file were compared with before; otherwise exit status 3.
- [x] Found and fixed in the third outside review: a restore, upgrade, rollback or `signalweave_init.py --stack full` did not notice an edge in the same
  stack that did not start, and going back could leave that edge out.
- [x] Found and fixed in the third outside review: a failed look at the containers left an empty backup directory; `--check --json` printed plain text for
  an unusable time zone, retention or profile (now `error` in the document); the edge drills did not notice a spool that drops events without a word.
- [x] Found and fixed in the fourth outside review: a journal frame is taken for an older journal's only if its salts can be older; a rollback of a stack that
  was taken down follows the profile in the backup; an unhealthy server always means status 3, with every failure named; a restore uses the recorded image
  under any name; the damaged-spool drill counts the events in the file that is set aside; `--check --json` answers with a document whatever fails first.
  Combinations of containers, backup and arguments, and pairs of failures, are tested with a faked podman only.
- [x] Found and fixed in the fifth outside review: an image named after a version is used only if it says itself that it is that version; a failure before
  anything was changed, such as a settings file that cannot be written, starts the containers that ran again; nested secret directories are restored; logs
  are said to be kept only if they are; the damaged-spool drill compares whole payloads. Each disk write of the script is refused in turn in the tests.
- [x] Found and fixed in the sixth outside review: after a failure `server_upkeep.py` decides from what is there (containers and their images, database files,
  settings file) and not from what a step reported; the two databases are replaced together or not at all; secret and settings files are replaced in one
  step and put back after a failed upgrade; every command can be repeated after a failure or names the next one, also when the settings file cannot be
  written after the snapshot was put in place. Tested for each injected signal, refused write and podman or compose failure, with a faked podman only.
- [x] Found and fixed in the seventh outside review: a restore claims a volume only with a random mark of its own run, stands once its settings file is
  written, and points every path that lay in the old secrets directory (such as `SW_COMMAND_KEY`) into the new one; other paths are named in the output.
  Containers of the project that do not run are named with the command to start them. Init keeps a settings file that another run made meanwhile.
- [x] Found and fixed in the eighth outside review: a rollback keeps what it replaces in a directory that it made itself; the way back compares files with
  what the upgrade wrote, so an edit made meanwhile stays; a backup records which settings name something in the secrets directory, and a restore moves
  only those; init reads a settings file that was made meanwhile again and never builds over the name of a release; a rollback journal that was never
  synced is passed over as SQLite does; printed commands quote their paths; the documented stop includes an edge beside the server.
- [x] Found and fixed in the ninth outside review: `init_secrets.py`, init and an upgrade add to the broker's `passwd` and `acl` only what is missing, so the
  operator's own accounts and rules stay; an upgrade never changes the password of a node; a node cannot take over an account that was not made here; init
  and upkeep go by the settings file alone and name settings of the shell or of `.env` that they do not use; a rollback journal is passed over only if its
  fixed bytes and its count are all zero, as SQLite leaves them before the first sync; a restore moves only the paths that the backup records.
- [ ] The broker's configuration is not in a backup. A client account of the operator that still connects after an upgrade is not in the smoke test.
- Limit: a needed broker rule that the operator took out comes back with an upgrade.
- [x] (CI job `upkeep`, synthetic data) First run of the upkeep commands on real containers, on a throwaway project: backup, upgrade to a sick image, rollback
  across a schema change, restore into a second project (with the first one taken down; a restore beside a running one is untried). Least trusted until then: the swap of the databases in the volume, and what podman-compose leaves when `up` half fails.
- Limit: settings that use `${VAR}` or a trailing comment are taken as plain text; there is a very short window for an edit between the last comparison of a
  file and putting it back.
- Limit: a secrets directory reached through a symbolic link is not recognised when a restore moves paths, only named.
- [x] (CI job `upkeep`, synthetic data) Run `tests/server_upkeep_smoke.sh` with a rollback that needs the snapshot (hard link in the volume) and a restore (volume label).
- [ ] A kill in the instant between moving the journal aside and replacing the database leaves the full copy only in `replaced-<time>` of the backup, which a
  repeated rollback does not use.
- [ ] `--reissue-certs` deletes the old certificates before it makes new ones. If that fails, run it again.
- [ ] Run `tests/server_upkeep_smoke.sh` with a rollback after `down` of a full stack and a restore whose image name has moved.
- [ ] A tool that brings the events of a damaged spool back into the queue.
- Limit: a last journal frame damaged in its page and its salts so that it looks one generation older cannot be recognised without the `-shm` file.
- Limit: whether the edge runs is read once. One that starts and crashes again right away can pass.
- [x] Owner decision (2026-12-26): the server starts by itself after a reboot, by a helper that somebody installs (ADR-0043, `scripts/server_helper.py`,
  `tests/test_server_helper.py`, `tests/test_gaps_server_helper.py`,
  `tests/test_server_power_cuts.py`). It replaces the example user unit, which was never tried.
- [x] Update the server from the dashboard (ADR-0043): `server_upkeep.py prepare`, the requests (`tests/test_server_requests.py`, `tests/test_server_routes.py`), the card on
  Admin (`tests/dashboard_smoke.py`, with made-up answers).
- [x] The helper with real podman and systemd in a container (`tests/server_helper_smoke.sh`): a start with nobody signed in, a stopped container that stays stopped, an upgrade, a failed
  one, the way back, the power cut at steps of an upgrade, a restart of the unit while the server runs.
- [ ] **Before anybody relies on the helper**: the same on a real computer, with a real reboot and a real power cut. A clock that is wrong at boot was tried with stand-ins only.
- [ ] The helper does not wait for a podman-compose that goes on after its command was killed. With one that takes longer than the 30 seconds until the unit starts again, two could work at once.
- [x] The helper for a server from a bundle that runs without internet: `prepare --bundle` (experimental; `tests/test_offline_upgrade.py`, podman simulated).
- [ ] The same with real podman: `tests/offline_smoke.sh` and `tests/server_helper_smoke.sh` do not take this way yet, and no power cut during such a switch was run.
- [ ] Say in "Needs attention" when the helper waits for a person, or when 8 backups are there. Today only the card says it.
- [x] Found and fixed in two outside reviews: `recover` passed a cut-off end of the `-wal` file as an ordinary unfinished write. Any frame after the last
  commit is `INCOMPLETE` now, unless the `-shm` file shows that it was never committed. That file also shows a transaction that is missing as a whole.
  Without it, a rolled-back transaction that is still in the journal is called `INCOMPLETE` too: always copy the `-shm` file along.
- [x] Found and fixed in an outside review: `carry` took a full target for damage of the source, and a rollback could install part of the events. Only
  damage of the source is a doubt now; any other error ends the carry and the live database stays.
- [x] Found and fixed in an outside review: a rollback, a failed upgrade and a restore could claim success with containers of another image, and
  `restore --no-start` without any containers. The containers are checked now (exit status 3).
- [x] Found and fixed in an outside review: a failed restore could delete a settings file that another process had made; a signal just after the switch
  ended in "the server is as it was"; a list of later changes that could not be made was not said to be missing.
- [x] Found and fixed in an outside review: `--reissue-certs` reset custom ports and dropped added settings, and the documented compose commands did not
  name the project.
- Limit: backup and rollback use the snapshot tool inside the image. Images built before these fixes keep its old behaviour, also on the first rollback
  to one of them.
- Limit: a `-wal` file cut to 0 bytes, or cut exactly between two transactions without a `-shm` file beside it, leaves no trace.
- [x] (CI job `upkeep`, synthetic data) Run `tests/server_upkeep_smoke.sh` again: the fixes above were tested only with a faked podman.
- [ ] Run a backup, upgrade and restore on a real server with a real Pi edge and a large database, and time the stop. Docker and arm64 are untried too.
- [x] Run `tests/server_upkeep_smoke.sh` in CI (CI job `upkeep`).
- [x] Found and fixed in the closing review: when the snapshot takes the database's place, its older, shorter retention made core's first sweep delete
  events that had just been carried over. The longer of the two settings now applies per category; a shorter one is listed, not applied.
- [x] Found and fixed in the closing review: a database made before the node list could forget a node (e209080) was refused, so such a server could not be
  backed up or upgraded. Older versions than that are not tested.
- [x] Found and fixed in the closing review: git did not ignore the documented `second-secrets/` and `second.env` of a restore beside an install.
- [x] The whole suite runs on PostgreSQL 16 without failures (`SUITE=1 tests/postgres_run.sh`). Two cases of
  `test_an_event_that_is_itself_bad_is_still_rejected_and_acknowledged` had failed because PostgreSQL can store those lab events; they are accepted there.

### Outside review, what a viewer may learn (2026-12-23)
- [x] Every route gives a viewer lists, totals and times made without events in zones that a camera may be masking now; `limited` says so by role. Alerts
  and their history follow the same rule, per camera. Node and server problems have no start time for viewers. A deletion that may have taken a zone
  report hides that camera's zones until the next one. The operators' map uses the same newest-report rule.
- Limit: a camera that is off for over 7 days shows viewers none of its zones, because "off" cannot be told from "masked".
- Limit: a viewer who keeps polling can see when a node problem appears in the list.
- [ ] Run the viewer rules on PostgreSQL.
- [ ] The Overview and Activity figures of a viewer do not say that masked zones are left out; History does.

### Outside review, dashboard (2026-12-23)
- [x] A form sends what it showed when its button was pressed, and confirmations name it: alert rules, retention days, zones (the camera is named and
  locked while its zones are edited), deletion of simulated events, consent deadlines, sign-in.
- [x] An older answer is no longer drawn over a newer one in any part of the Overview, in Admin, in the simulated-data line or in the node diagnostic.
- [x] A failed alert check or another time zone no longer brings back a dismissed banner; banners stay as they were at the last check that worked.
- [x] The page's idea of the server's time is not moved by a slow answer and follows a server clock that was set. It can be up to about 2 s off.
- [x] Corrected: the busy share of a radio reading is of the band, not of the time; a chart without arrivals has 0 as its most in a day; History does
  not say "all listed" while there are more events.
- [x] The keyboard-focus check compares pictures and notices an indicator that is not drawn; empty tables no longer count as listed.
- [ ] The overlap guards on the walk test, zones, presence, strips and the privacy card, and on the pending-command poll, have no browser check of their own.
- [ ] After a failed Admin load the poll for a waiting command stops until the view is loaded again.

### Outside review, storage and API (2026-12-23)
- [x] A damaged spool is never parted from its journal; a clock correction moves all loss times in one commit; an export that lost unread events to a
  deletion or sweep breaks off and is recorded as incomplete; audit records keep a typed filter only if it is a known name; shortening retention
  without `as_of` is refused; a day whose midnight falls in a clock change holds no instant of another date.
- [x] Second round: an edge killed while it sets a damaged spool aside finishes the same pair at the next start; a loss noted while a clock correction
  waits is no longer moved by it.
- [x] Third outside review: which zones a camera has. For viewers only the order of arrival counts: after a report without a zone, 2 hours of reports must
  name it before it is shown. Zone reports expire by receipt, and a deletion records whether it took any. For operators a push of zones or a walk test is
  refused (409), and the editor stays closed, while it is not certain which zones the camera has. Hidden events no longer change a viewer's `simulated`
  count, and deleting a status report no longer removes an outage from a viewer's history.
- [x] A zone report cut off half way (the connection drops between its events) looked like removed zones: the report now says
  how many zones it has (experimental). One case is left ("Revert of zones" above).
- [ ] A zone draft is not compared with a newer zone set of the camera when it is sent.
- Limit: when simulated reports were deleted, a time in which the server received nothing is listed in the alert history as each real node's own silence.
- [ ] Alerts: quiet hours that are changed while the server's clock is wrong, ahead or behind (by hours or days). A late event of earlier quiet hours can be sent, an alert
  can be missing when the wrong time comes round, or events of quiet hours are sent after all. Not new, not seen on a server. A full solution was tried
  (the time of the change estimated from the nodes' stamps, about 90 lines) and left out: too much for so rare a case.
- [ ] An alert history that a viewer has open keeps what it listed of a zone that is masked since, until it is loaded again, if a rule for any zone matched it
  (the server no longer sends it).
- [ ] `tests/test_server_upkeep.py` forks the test process for its container steps; with threads left by other tests in the same run Python warns of a
  possible deadlock (none seen).
- Limit: a switch of an alert rule can undo an edit saved just before, if a poll from before the edit is answered after it and the refresh fails.
- Limit: when answers overlap while the server's clock is corrected near midnight, History can open on yesterday until the next answer.
- [x] Fourth outside review: after a deletion or a sweep that took zone reports, a late one no longer counts as a camera's first (list `zone_reports_gone`, per
  sensor). Hidden events no longer affect what a viewer sees of other zones. The revert target of a push and the zones of a walk test come from the
  reading that was checked. Deleting one camera's reports no longer affects another.
- [ ] PostgreSQL: a zone report stored between the reading and the delete of one deletion is removed without being noted (from the code, not reproduced).
- [ ] Any event from a forgotten node, also one hidden from viewers, lists the node again (from the code).
- Limit: if an edge delivers only old reports for 2 hours, a masked zone can come back to viewers (ADR-0027).
- [x] Third outside review: finishing an interrupted set-aside never replaces another damaged spool, also after an older version ran in between; a node's
  loss report and the loss are stored in one commit, so a last report cannot be confirmed without its loss.
- [x] Fourth outside review: a damaged spool that has its final name counts as set aside even if the empty marker that reserved the number cannot be removed.
- [ ] A set-aside interrupted in an older edge version right after one interrupted in this version can pair a journal with the wrong damaged file (nothing
  is overwritten). Checking that the journal fits the file would show it.
- Limit: an export breaks off, though nothing is missing, when the newest matching event is deleted after it was read. Export again.
- [ ] Run the export-with-deletion check on PostgreSQL (by design only so far).
- [ ] `local_hour_span` for hour 0 where the clocks go back over midnight (analytics only, no current zone known).
- [ ] Clock correction of losses on PostgreSQL when the connection is lost during COMMIT: the retry may move times twice.

### Saved alerts (2026-12-22, branch `fix/saved-alerts`)
- [x] Saved alerts and alert history (ADR-0027, experimental). Rules for activity (event type, zone, weekdays, hours in site time, real or simulated)
  and for system problems are kept on the server, at most 20, with a cooldown, an on/off switch and quiet hours, and are audited. A matching rule shows
  one banner per cooldown on every view of an open, signed-in dashboard. The history is computed from stored events and keeps nothing of its own.
  Masked zones stay hidden from viewers after their last reports expire, and past system problems are listed only as far back as healthy reports are
  kept; the page says from when on. Tested on SQLite with simulated data only. On a simulated 90-day database on a busy workstation, the poll with 20
  rules had a median of 19 ms and the 90-day history 1,983 ms; a later fix made the 30-day history about 10 to 20 percent slower, and the 90-day
  figures were not measured again.
- [x] The saved alert tests pass on PostgreSQL 16.
- [x] Found and fixed in the closing review: "Show problems" and "Take me there" scrolled their target under the banners, and the quiet-hours form kept
  old hours after someone else had changed them.
- [ ] Measure the alert poll and the 90-day history on a Raspberry Pi, and repeat the 90-day timing on an idle workstation.
- [ ] Past system problems other than sensor faults and silence are not in the alert history.
- [ ] Masking the zone of a sensor that does not report zones (a door contact) takes up to 7 days to hide it from viewers.
- [ ] Two patterns in `scripts/attention_mutants.py` match nothing in the code (`retention_counts_health_from_the_node_stamp`,
  `F1_silence_before_a_gap_is_never_grouped`); this predates saved alerts.
- [x] Owner decision, 2026-12-23: alerts may leave the dashboard, only to addresses on the site's own network and off by default. Built: ADR-0028,
  `delivery.py`, docs/ALERTS.md (experimental).
- [x] Alert delivery and the MQTT states tried with a real Home Assistant 2026.12.3 (2026-12-26, `tests/homeassistant_smoke.py`, made-up data). Found and fixed: a retry that fell into
  its start was lost (`BACK_S`); a Home Assistant started while core was off showed old states as new (`KEPT_S`); the example said "system : 1"; the MQTT settings had moved.
- [ ] Alert delivery: a real phone; mail tried with a real mail server (built, experimental, ADR-0044).
- [ ] Alert delivery: a try that falls into the start of Home Assistant is lost if core did not notice that it was off. A GET on the webhook would tell (405 if the id exists, 200 if not), and also a wrong id, but only for Home Assistant,
  and it writes a warning into its log each time. Owner decision, because ADR-0028 lets core send nothing but the messages.
- [ ] Alert delivery, rare cases left from the last review: if core's clock ran ahead when a rule was chosen and is corrected later, a late event of those
  minutes may not be sent; after a save whose follow-up request fails, the next save can be refused once; a save that hangs keeps the button
  disabled for the next person who signs in on that tab; a test is lost if the settings change while its connection fails.
- [x] Coverage beside every count (ADR-0029, experimental): dashboard, `/api/history`, export rows, alert history, `cameras_now`, sent messages, walk
  test, `/api/rf`, rain comparison, Home Assistant, `/metrics`. `tests/test_coverage_agree.py` checks that they say the same of the same time.
- [x] Coverage where it was still missing (experimental, made-up data only, `tests/test_watched_gaps.py`): vehicles present in Home Assistant, part of a
  walk test, the presence list, unrecognized devices, changes and lost events on the timeline, lost events in the CSV report, changes in the alert
  history and banners.
- [x] Changed radio and detector settings are listed for operators (experimental, made-up data only).
- [ ] Changed settings: the radio baseline (`/api/rf/baseline`, unusual bands) does not mark a comparison across a change; a radio's changes end with
  the retention of its descriptions; a moving node's switch of radio settings is not listed.
- [x] Coverage on request for `/api/events`, the first-run counts and the history choices, and metrics for radio coverage and camera setup changes
  (experimental, made-up data only, `tests/test_watched_counts.py`).
- [ ] Coverage still missing: alert messages say nothing of changes; the dashboard itself does not ask `/api/events`, the first-run counts or
  the history choices for their coverage. Owner decisions:
  whether a changed privacy mask is said, and whether Home Assistant keeps showing a presence state while its sensor is silent.
- [x] Coverage tried with a running Home Assistant: the state *unknown*, `expire_after`, and retained messages after a restart of Home Assistant.
- [ ] Coverage: try it with a real outage and a Pi; measure the alert poll there (32 ms for the word alone on a loaded workstation, 4 cameras, 90 days, 20,000 audit records, so it is kept 30 s).
- [ ] Coverage: a sensor that is no camera (weather, radio, door) cannot be marked as removed. It counts as silent in the history until its reports expire or
  its node is forgotten.
- [ ] Alert history: from when on problems can be read back (`readable_from` in `problems.py`) still goes by the oldest report left of any node after a change of
  the retention, also for a viewer and also of a forgotten node. The coverage no longer does (`_kept_from`).
- [ ] Coverage, page: a sighted keyboard user cannot open a single cell of "Arrivals by hour of week" (the marked corner is explained below the table).
- [ ] Coverage (ADR-0029): a camera that cannot write its preview picture should not count as a faulty camera; the node should report whether its clock
  is synchronised, and its detector's model, threshold and frame rate.
- [x] Count check (ADR-0030, experimental): `accuracy.py`, `countcheck.py`, `static/countcheck.js`, five routes under `/api/countchecks`. Tested with
  made-up data; the browser part, with a whole check at phone width, is `tests/dashboard_states.py count`.
- [x] Count check for lines, one way at a time (experimental, made-up passages only).
- [ ] Count check: do one at a real camera, by day and in poor light, on a real phone (iOS Safari as well), and record it in the benchmark log.
- [ ] Count check: the tolerance of 5 s before and 10 s after a tap is reasoned, not measured.
- [x] Daily and weekly CSV reports (experimental, ROADMAP item 7): `GET /api/report`, `arrivals.totals`, a card on the Activity view.
  `tests/test_reports.py` checks that they say what the dashboard says of the same day.
- [ ] Coverage: a camera only says whether it can tell vehicles. A report goes by what else it sent, so one that tells people but no vehicles (none of ours)
  reads `motion_only` there until its first person, and always on the dashboard. The node would have to report which kinds its detector can tell.
- [ ] `/api/summary` reads all camera events of its period into memory (a report reads a day at a time).
- [ ] Reports: try one with data of a real camera and in the spreadsheet programs people use (some locales expect semicolons, as for the raw export).
- [x] A camera that keeps sending the same picture reports a fault, and its time counts as not watched (2026-12-24, ADR-0032, roadmap item 5 in part).
  EXPERIMENTAL and off by default (`view_checks = ["frozen"]`). Tested with made-up pictures only.
- [ ] Frozen picture: measure on a Raspberry Pi with a webcam, by day and by night for a week, whether a good camera ever repeats a picture. Then decide
  the default. The same for a network camera with H.264 or H.265 and a still scene (longest run of the same picture).
- [ ] Frozen picture: a camera that already reports another fault keeps that cause on the list, because the node reports only the first and the fifth
  failure in a row.
- [x] A camera that is covered, in the dark or was moved gets a note beside its counts, and an advisory (ADR-0035, roadmap item 5 in part).
  EXPERIMENTAL and off by default (`view_checks = ["blocked", "moved"]`). Tested with made-up pictures only.
- [ ] Blocked and moved: a week in place and ten trials of each on a Raspberry Pi with a webcam, with numbers only. All limits in `view.py` are
  first values. Then decide whether such time counts as not watched or not known.
- [ ] Owner decisions on moved cameras: keep a coarse outline on the node's disk, so that a move across a restart is noticed (now: no); stop the preview
  while a camera counts as moved, because its masks may not fit (now: only the advisory); whether an unlit night counts as not watched (now: a note).
- [x] Owner decisions (2026-12-29): no stored feedback on unusual hours, and the attention gap clock stays as built. Push through a cloud service stays
  not planned.

### Dashboard for a household (2026-12-22, branch `fix/dashboard-finish`)
- [x] Retention: shortening any category, by level or by days (form or `PUT /api/retention`), needs a dry-run count and a confirmation with that count
  and its time (`as_of`, 15 minutes); a changed count is refused (409). Lengthening does not ask. Audit kind `retention.shortened` added.
- [x] Plain names for event types, retention categories, preset bands, states and audit actions in `static/names.js`, also used by saved alerts. A test
  fails when a registered name has none; unknown names are shown as they are. "Motion seen" says how much of the picture moved.
- [x] Phone layout at 390 px: tables as blocks, readable chart labels, full-width 24-hour strips.
- [x] Setup checklist on the Overview from stored data (`GET /api/setup`, admin, read-only). It grants nothing and hides itself when complete. "A real
  sensor has reported" counts a stored real reading or working report from any time, so an outage or switching the sensor off does not reopen it; one
  failed poll or the first "ok" after a start does not count. The command for a simulated sensor follows what the sensor is, not its id.
- [x] Viewers have no Admin view; viewers and operators see no admin controls or shell commands.
- [x] Empty states tell apart nothing stored, not ready yet and nothing unusual. The Overview shows attention, figures and recent events first.
- [x] An answer of `/api/attention` that a newer load of the Overview overtook is no longer drawn over it. This was the suspected, never confirmed, cause
  of `tests/dashboard_smoke.py` stopping now and then at the advisories step ("Worth a look" not found) on a busy machine.
- [x] Tests: the dashboard smoke covers all three roles and the phone size; `tests/dashboard_states.py` seeds an empty, a simulated and a real-marked
  install. The smoke script needs data that ends at about the current time.
- [x] The retention and checklist tests pass on PostgreSQL 16.
- [x] Found and fixed in the closing review: on the day of the set-up, the last checklist step told the admin to delete all events of that day, which undid
  the finished steps and emptied the sensor lists. A deletion can now be limited to simulated events (`simulated_only` in `/api/delete`, audited), and
  the step says so. The audit log no longer calls a deletion of every kind "kind of event: no", and an empty sensor list says why.
- [ ] Deleting all events of a range that includes today still empties the sensor lists and zones for up to an hour. The page does not warn of it (the
  handbook does).
- [ ] Tests for the SQLite-only branch of `privacy_surface.forget_count` (4 surviving mutants, older code).
- [ ] Remove shell commands from `/api/attention` for non-admins on the server, as the digest and progress routes do. Today only the page hides them.
- [ ] The checklist step "a real sensor has reported" opens again once every real reading and working report has expired or was deleted.
- [x] Owner decision (2026-12-29): no typed display names for nodes, sensors and zones.

### Choose a prepared sensor in the dashboard (2026-12-24, branch `feat/sensor-options`, experimental, ADR-0031)
- [x] `[[option]]` blocks, `sensor.option` events, commands that carry only names, `GET /api/sensor-options`, a card in Admin, buttons in the setup
  checklist, the password again for a real sensor, "Sign out everywhere", `--offer`, `sensor offer` and `sensor withdraw`, `pi_deploy.py add`.
- [ ] Try it on a Raspberry Pi with a GPS, a radio and a camera: each choice, back again, the device unplugged, power cut during a choice, a driver
  that takes the process down. Until then it stays experimental.
- [ ] A crash loop caused by something else, or three power cuts, while a choice is on trial also end the choice: the node cannot tell why. If its state cannot
  be saved (full disk), the runs are not counted and a choice that crashes the node is not given up.
- [ ] After a swap, a driver read that hangs can still hold the device. The new camera then reports a fault and tries again until the device is
  free (`tests/test_vision_live.py`); a driver call that never returns needs a restart of the edge, as for a camera that is switched off and on.
- [ ] A mask in an option that cannot be read ends the choices and warns in the node's log only; the dashboard does not show it.
- [ ] `sensor use` and `sensor remove` keep the settings of before in `edge.toml.bak`, as they always did; only `sensor withdraw` deletes it.
- [ ] While an earlier command has no answer, a later one to the same node waits, for an hour at most each, unless it only switches sensors off.
  The answer leaves behind the node's stored events, so after a long outage it can take minutes. Answers could go first.
- [ ] An "off" that names several sensors is refused as a whole if the node no longer has one of them (an earlier "off" of the others stays). The dashboard
  sends one sensor at a time.
- [ ] The attention list tells a person to send a change again that failed on the node; for an "off" that could not be saved that is not needed.
- [ ] If core dies between queueing the stop of an ended consent and noting its number, a renewal cannot withdraw that stop, and the sensor ends off.
- [ ] Not limited: how many "off" commands an admin session may queue in a row. Each replaces the one before, but leaves a row and audit records.
- [ ] "Last settings change" of a node can show what is left of an older change, with its old time, when a later "off" went ahead of it.
- [ ] After going back to the version before (3ed3fdc): a replaced change is shown as timed out; Revert of a choice answers with an error (500) and changes
  nothing; Revert of zones of a sensor with a choice answers 200, and only a node of the new version refuses them; a choice that waits is still sent; a node
  that went back too forgets which sensors are off if there are more than 16 in its file, and all zones if more than 8 cameras have some (docs/DEPLOYMENT.md, "Upgrade and roll back").
- [ ] A node without choices is not told the earlier numbers of a command (`was`, ADR-0010), so an "on" or zones can be carried out twice there if the
  answer is late and an "off" went ahead. It could say in its status that it reads them.
- [ ] A choice with an "on" whose start takes the node down is answered as failed, though the choice stays. If that answer is late too and an "off" goes ahead of
  the command, the choice is made once more.
- [ ] In the report file a change of the choice stands in `setup_changes` of the site's row only, as for software, and not in the rows of the camera's zones.
  A real camera that was a simulated one for a time is not named there: that time counts as not watched.
- [ ] The attention item of a sensor that its node switched off by itself (`state_unreadable`) stays if the sensor is then taken out of `edge.toml`, as that of a failed one does:
  only Ignore ends it.
- [ ] After the server went back to the version before and forward again, a choice that was made meanwhile is recorded as a change up to an hour late, and a count check
  that runs then has no result.
- [ ] Core keeps the name of each node that ever had choices (`knows_choices:` in `settings`), also after Forget: without it a late command could be carried
  out twice when the node comes back. Such a node that then runs the released version refuses a command that was overtaken by an "off": send it again.
- [ ] A node whose clock was years ahead at its very first start refuses a command that was overtaken by an "off". Send it again.
- [ ] A command just below 16 KB can get too large through the list of its earlier numbers. It is then refused as too large.
- [ ] A choice with a name that says too much ("anns-room") is reported as it is; nothing checks it but the person who writes it.
- [ ] `pi_deploy.py add` works for a server with the usual project name only.
- [x] Owner decision (2026-12-28): a new version is brought to the server or a node by terminal; nothing is uploaded from the
  browser. Switching between prepared versions is built (ADR-0043). Versions of a node: see ADR-0037 below.

### Read-only API tokens (2026-12-24, branch `feat/api-tokens`, experimental, ADR-0033)
- [x] Tokens that only read, on 16 routes: `tokens.py`, `static/signin.js`, `/api/tokens`, two commands in `signalweave_api.users`. `tests/test_api_tokens.py`
  walks every route the API has; the browser part is in `tests/dashboard_smoke.py` (`SW_WRITE_TESTS=1`).
- [x] Tried with a real tool: a REST sensor of Home Assistant 2026.12.3 (docs/DEPLOYMENT.md). It cannot check our certificate.
- [ ] Try one with Grafana.
- [ ] Look at which address the audit log gets behind rootless podman. If it is always the gateway's, the limit of 5 addresses says nothing.
- [ ] The copy button and the box with the new token on a real phone.
- [x] Second step at sign-in, the other half of ROADMAP item 8: below.

### Feet below the picture (2026-12-24, branch `fix/feet-at-the-edge`)
- [x] A box that the lower edge of the picture cuts off ends at exactly 1.0, and no zone contained that point: whoever stood close to the camera all the time
  was not counted, also in the zone of the whole picture. The camera's version is 0.0.2, so the dashboard says that counts before and after may differ.
- [x] A camera with a zone of `masked_zones` does not guess. It does not follow by speed either (ADR-0036): tracks are those of before 0.0.2. Only the first
  zone needs more than the last sighting if the feet were seen in the protected one: who walks out of it and is gone within about 3 s is not told of. Reviews found ever new ways in which a guess told of somebody in
  such a zone under the name of the zone beside it (lost for a while and back with the feet cut off, motion at both sides of a body, the margin).
- [ ] Tell a camera that runs as an isolated plugin which of its zones are protected. It has to treat every zone as one now: it follows nobody by speed,
  tells of fewer people who cross two public zones quickly, and holds nobody in the protected zone until the feet were seen there for long enough (ADR-0036).
- [ ] So somebody whose feet are cut off for the whole visit is still not counted by a camera with such a zone.
- [ ] How often this happened with a real camera is not known. Compare a count check before and after on the Pi.

### Second step at sign-in (2026-12-24, branch `feat/second-step`, experimental, ADR-0034)
- [x] Codes of an authenticator app, recovery codes, the rule for admins or everyone, the ways back on the page and on the server: `secondstep.py`,
  `static/signin.js`, `/api/account`, `/api/accounts`, three commands in `signalweave_api.users`, `signalweave_init.py --reset-second-step`.
  `tests/test_second_step.py`; the browser part is in `tests/dashboard_smoke.py` (`SW_WRITE_TESTS=1`).
- [ ] **Before anybody relies on it**: ten minutes with a real phone. Two different apps, the typed key and the link, a recovery code, another phone.
- [ ] A password manager with the code field; a screen reader with the window.
- [ ] A rollback to an image without it with real podman: what is asked of the old image is tried with its source only.
- [ ] Owner decision: switch on "admins" on the real server, after the try with a phone and with the clock on NTP.
- [ ] Owner decision: offer it to new installs during set-up. Recommended: not before it was used for some weeks.
- [ ] Owner decision: a QR code, if typing the key turns out to be a nuisance.
- [ ] A session made while the clock was far ahead lasts until that time (as before the second step). The browser drops its cookie after 12 hours.

### Versions of a node in the dashboard (2026-12-24, branch `feat/node-versions`, experimental, ADR-0037)
- [x] The dashboard shows the versions of each node installed with `--remote-updates`, switches to the one that was brought there or the one before, and the node
  comes back by itself if the server gets no event from the new one. Tested with a stand-in for systemd, cut off before every line of the switch, and with
  a real process that is killed. `pi_deploy.py --stage-only --also node=user@pi` brings a version to several nodes.
- [x] A run on a Raspberry Pi 5 (2026-12-26, [measured](research/HARDWARE-BENCHMARKS.md)): a switch and back, a version that does not start, one that delivers nothing. The node may start the second unit from inside its own; about 2 s from the command to the first report of the next version. How long the camera sees nothing was not measured.
- [ ] **Still to try on a Raspberry Pi**: the plug pulled during each step, and whether the second unit runs after a reboot. Until then the guide calls it experimental.
- [ ] A node that goes back because nothing was delivered shows those five minutes as "not known" with the reason `clock`: they began without the server, so nothing proves the clock. Right, but the word misleads.
- [x] What a sensor had still to tell when the node stops (`last_events`) went lost at each stop, also a normal restart. It goes into the queue now, and the next run sends it.
- [ ] Five minutes are a guess: not measured over WiFi, or with a long queue. A node with many waiting events can go back although the version is good.
- [ ] `STATE_FORMAT` is raised by hand. No test notices that a change of the files needed it.
- [ ] Not built: a check of anything but "an event arrived"; signed versions. Bringing a version to a node stays with the
  terminal (decided 2026-12-28).

### A Pi without internet (2026-12-25, branch `feat/offline-pi`, experimental, ADR-0039)
- [x] `scripts/offline_bundle.py` (`make --nodes-only`, `check`), `pi_deploy.py --bundle`, `--wheels` with hashes and a camera. `tests/test_offline_bundle.py`,
  `tests/test_offline_pi.py`; `tests/test_offline_install.py` installs and updates for real in a sandbox without a network (amd64).
- [x] The trials on a real Pi without a network are in `research/HARDWARE-BENCHMARKS.md` (prepared, never switched on).
- [ ] On that Pi: switched on with a server.
- [x] The server's images in the bundle, `SW_PULL=never`, update and restore from it (ADR-0040, `tests/test_offline_server.py`, `tests/test_offline_upgrade.py`; podman is simulated there).
- [x] An update and a restore from a bundle with real images (2026-12-26, one amd64 computer, mosquitto 2.1.2 and 2.1.4; the older one started on the queue of the newer one).
- [x] The same without a network, as a script that anyone can run: `tests/offline_smoke.sh` (real podman, own stores, no sudo, a counter for what tries to leave; 2026-12-26, one amd64 computer).
- [x] No step leaves a volume without a name behind (2026-12-26: the broker made two with each new container, a plugin container one if it had to be removed by force; `tests/test_volumes.py`, and a count in `tests/offline_smoke.sh`).
- [ ] The same with Docker: not tried.
  It does not see what a container tries on podman's own network and fails there, and its nodes are containers with simulated sensors, installed by hand and not by `pi_deploy.py`.
- [x] The CI job `offline` on GitHub (podman 5.7 there too): the namespaces work, and it found the question for `mqtt` below.
- [ ] While the broker is stopped, podman passes core's question for `mqtt` to the DNS server of the site (THREAT-MODEL T32). No setting of the compose file prevents it without breaking short names of alert
  receivers. What could: core asks for a name in podman's own domain (needs that name in the certificates of every server, and another one for Docker), or an option of aardvark-dns. Docker was not tried.
- [ ] A real closed network with a real Pi, once, recorded in `research/HARDWARE-BENCHMARKS.md`: install, clocks without internet, update, restore.
- [ ] `podman restart` failed about every second time in that script's namespace with podman 5.7 ("unknown FS magic"), never in an ordinary session (0 of 20). The script stops and starts instead.
- [ ] Three rare cases in which a message does not name the way that works (found with random orders on a simulated podman): a plain `upgrade` of a stopped server whose folder was moved, without
  internet, gives only the start line (the `git checkout` helps); after a failed plain upgrade and an `image prune -a` the way back names the version before, whose broker is gone; and after `podman untag` of the
  pinned name the setup command says `git checkout` although the folder is there already.
- [ ] Owner decision: camera packages always in, as built (`--no-camera` leaves them out)?
- [ ] Owner decision: `--wheels` refuses folders with other versions than the list, as built?
- [ ] A signing key: the owner holds any, offline (decided 2026-12-29). None exists; until then a bundle proves only what ADR-0039 says.
