# Review the synthetic trip

The optional [private journey journal](PRIVATE-JOURNEYS.md) uses a separate owner database.
Its plaintext transfer files require trusted storage and separate deletion.

From the checkout with the project dependencies installed, use a new output folder.

```sh
.venv/bin/python scripts/journey_demo.py --out /tmp/signalweave-trip
```

Open `/tmp/signalweave-trip/index.html` locally. No service, hardware, network, credentials or
real coordinates are needed. Omitting `--out` writes the JSON result to standard output.
All dates are fixed in UTC. Each trip starts at 14:00 on 29 December 2026.

- Look for the short traffic stop, then a GPS gap from 14:02:20 to 14:03:00.
  The short stop does not split the journey. At 14:05:20 the first mark coincides
  with a gate opening at home. The receiver reports overflow ten seconds later.
- The edge reopens its spool and local state at 14:05:40. The second mark at 14:08:50
  is in another segment. One phone report at 14:09 is delivered twice. Expect one review
  citing both reasons, two marks with missing camera evidence and no audio.
- Both trips return home at 14:20:20 after a sustained stop. Both report two presence
  episodes for enrolled equipment and drain the spool. The control has no safety reports
  and no review request. No decision in this demonstration attributes a device to a person; the separate
  experimental association rule (North Star §7, ADR-0058) may report a bounded probability without a
  persistent identity.

## Portable GPS input

Experimental. The replay generates synthetic gpsd TPV messages for the outward and
return legs. The same local evaluator can attach to a single existing GpsdGps instance
before its first poll. The caller chooses a portable receiver with position set to false.
Fixed nodes do not bind automatically. The adapter continues publishing its ordinary
gps.fix events at the configured period. Poll frequently enough to hear new reports
within 15 seconds. No additional GPS connection or RF stream is opened.

```python
from time import monotonic
from signalweave_analytics.journey import Journey

trip = Journey()
gps = adapter.bind_journey(trip)  # existing portable GpsdGps with position=False
# The edge loop polls the adapter. Use the same time base for owner actions.
trip.report(source_id, gps.elapsed(monotonic()), "mark")
```

The evaluator needs a 2D or 3D fix, UTC timestamp ending in Z, speed in m/s,
coordinates and a horizontal error estimate in metres. It uses eph or the combined
length of epx and epy. Track is optional. Errors above 30 m, age over 15 seconds,
future timestamps and jumps beyond 100 m/s plus both error bounds break coverage.
No speed is inferred when the receiver omits it. The last accepted UTC time prevents
a repeated fix from restoring coverage. A clock correction can leave coverage
unknown until timestamps advance again.

Coordinates stay in the transient evaluator for distance checks. Save only Journey
state. A gap clears position anchors and suspends dwell. After a process restart
the movement dwell needs a new anchor. For a restored trip after a device reboot,
pass reboot=True to bind_journey. A lower uptime also triggers this recovery.
It preserves report order and manual pause, clears dwell and adds a coverage gap
if required. The elapsed time across the outage is unknown. Continue using
gps.elapsed for marks and controls. A restored snapshot must belong to this node
and journey. The caller owns checkpoint storage and reboot detection.

The simulator and [optional local worker](PRIVATE-JOURNEYS.md) share the same home-zone
rules. The adapter alone needs an explicitly supplied zone. Phone fallback, hardware
accuracy and power-loss trials remain open. The replay
folder contains no raw coordinates, bearings or speeds.

## Manual session rules

The shared `Journey.control(at, action)` method accepts start, pause, resume and end with
monotonic elapsed seconds. These controls work without a fix. A pause suspends GPS
processing for this trip and clears dwell timers. Safety marks remain available without
a segment assignment. Resume requires a fresh fix. These are evaluator controls only.
They do not switch off cameras or home monitoring. There is no live recording in the demo.

## Verify and replay

```sh
.venv/bin/python scripts/journey_demo.py --verify /tmp/signalweave-trip
.venv/bin/python scripts/journey_demo.py --replay /tmp/signalweave-trip/sensor-events.jsonl --dry-run
.venv/bin/python scripts/journey_demo.py --replay /tmp/signalweave-trip/sensor-events.jsonl
```

Verification reads only the three named files and compares them with the SHA-256 manifest.
Keep a trusted copy of the manifest separately. Checksums establish consistency only.
Files persist until the operator deletes them. This is a synthetic export without media.

Replay accepts a bounded, synthetic subset of the current event envelope. The full batch
must fit in 4 MiB and 4096 lines. Individual records over 16 KiB are rejected. Dry run
checks the projection and identifiers before any ingestion. Replay orders accepted events
by time into a fresh in-memory core. No production store, live alert or private report is
involved. It uses the demo end time and rejects future events. Events aged 72 hours or more
count as expired. The supplied projection yields 129 accepted sensor events and two enrolled
episodes. Repeating a line increments the duplicate count. A conflicting copy is rejected.
Replay of the sensor file alone cannot reconstruct private marks, speed or precise routes.

## What runs where

Baseline `d5f3a0b5da6917460132d81f612fac6a839ce1f3` from upstream main. The existing live
path is CameraAdapter → EdgeNode → PrivacyFilter → SQLite Spool → MQTT transport →
CoreService.ingest → event storage → authenticated /api/history → dashboard History.
Core repeats schema, identifier and consent checks. Confirmation clears local payloads.
The shared journey rules belong in analytics so edge and core can use the same replay clock.
The demo calls edge policy and core directly, with separate home and portable paths.
Every portable sensor delivery is retried before confirmation. Private reports stay in a
separate temporary SQLite journal and are copied twice to an isolated review store.
This checks recovery from a scripted restart. Real power failure, authenticated private
sync, overlapping evidence holds and exact live expiry remain open.

| Feed and contract | Clock and validity | Projection, retention and failure |
|---|---|---|
| gpsd TPV or frozen simulator | UTC fixes, monotonic seconds, speed in m/s, displacement and uncertainty in m | Sensitive gps.fix, standard. Demo retains fix and movement only. Invalid or stale samples break dwell and suspend segment confidence. |
| Camera frames via SDK | Capture UTC and normalized boxes | Sensitive visitor events, standard. Coarse clothing on eligible images. Hidden regions withhold labels. Low light can yield unknown. |
| Enrolled presence via SDK | UTC changes of state | Sensitive, short. Revocable enrollment reference. Silence never implies departure. Withdrawal erases linked history. |
| Contact via SDK | UTC open or closed | Standard, gate state. A home node stays active on its own schedule. |
| Approved receiver summary | UTC, calibrated dBm and occupancy fraction | Aggregate band power, standard. Suspect, overflow and uncalibrated inputs yield health only. No raw samples. |
| Owner mark or phone warning | Original source key and elapsed seconds | Separate synthetic journal for the run. Nearby reports stay informational. Copies share one key. No private household API. |

## Pico and release checks

Pico is a logical host. The tested Pi and Pico may differ. The existing operator preflight
`python3 scripts/pi_preflight.py` lists local facts without opening devices. Verify the
capture owner, driver versions, clock, available storage, GPS fix, camera and power budget
on site before any integration. No service changes or physical tests accompany this release.

- **Experimental** — replay, clothing estimates, enrolled episode counts, SDK summary input.
- **Hardware-dependent** — field accuracy, temperature, battery, camera coverage and RF calibration.
- **Unsupported in this increment** — transmission, live journey recording, automatic Android ingestion.
- **Proven** — no new hardware capabilities promoted. See [measurements](../research/HARDWARE-BENCHMARKS.md).

Upgrade the core and dashboard before the cameras. The two optional color keys require no
envelope or database migration. Older servers reject events that include them. Roll back
the producers first, drain outstanding messages on the newer server, and keep the newer
reader for labeled history. Test both stores and restore a disposable backup before release.
Require independent review and green CI. Keep outbound contact and recording off.

## Synthetic commit check

`TMPDIR="$PWD/.venv" .venv/bin/python scripts/journey_demo.py --benchmark` uses a temporary
SQLite file on the checkout filesystem. It measures 100 successive owner marks, including
rule input and local commit, and checks recovery. On 29 December 2026, on an i9-12900H
workstation with ext4 while tests ran, the batch took 365 ms. Median 3.37 ms,
p95 5.15 ms, p99 6.69 ms, maximum 7.22 ms. This excludes UI, media, network and device
latency. The two-second end-to-end field target remains unverified.

## Verification record · 29 December 2026

Local Linux workstation, isolated databases and synthetic inputs. Independent review
covered the new rules, receiver lifecycle, episode history and camera filters. The initial
test run overlapped edits and was stopped. A clean detached upstream worktree replaced it.

- Setup with `uv pip install --offline -p .venv/bin/python -e ".[mqtt,api,vision,dev]"`
  succeeded from cached packages. The read-only `scripts/signalweave_init.py --check --json`
  passed with a warning about a different local server image. No deployment was attempted.
- `SW_TEST_PART=i/10 .venv/bin/python -m pytest tests -q` for i from 0 through 9 passed on
  clean upstream (9,987 passed, 17 skipped). On the implementation branch the first pass
  uncovered a detector without pixels. After fixing it, all ten partitions passed
  (10,029 passed, 17 skipped). Skips include optional PostgreSQL, model and scenario-specific cases.
  The late changes to manual controls, closed trips and checkpoint recovery were verified
  separately with 49 passing tests across test_journey, test_journey_demo, test_sdr_summary
  and test_timeline. Counts overlap.
- With the cached pg extra, `SUITE=1 bash tests/postgres_run.sh -k 'test_postgres or test_clothing or test_timeline or test_journey'`
  passed the 12 comparison tests and 38 selected PostgreSQL cases. The 12 comparison tests
  skip inside the second pass by design. The rest of the PostgreSQL suite was not run.
- `tests/dashboard_states.py` passed 261 checks. `tests/dashboard_smoke.py` passed 617 checks
  read-only and 834 on a disposable write-enabled server with viewer and operator accounts.
  The latter skipped the staged-version challenge and prior-day viewer history because the
  fixtures lacked a prepared version and remaining zoned history. A separate Chromium check
  confirmed upper and lower clothing filters together.
- `scripts/mutants_new_modules.py` passed for journey (191) and sdr_summary (108).
  Ruff, JavaScript syntax, dependency pin checks, document links and offline manifest verification passed.
- No hosted CI, image builds, container fault campaigns or field trials were run for this branch.
  Existing broker, transport, spool implementation, core ingestion and deployment profiles were unchanged.
  Android tools were unavailable. No capture, transmission, mobile pairing or external messaging was enabled.

## Interactive Tactical rehearsal

Run from this checkout after setup. Choose a new filename each time.

```sh
.venv/bin/python scripts/journey_demo.py --tactical /tmp/Tactical.html
```

Open the resulting HTML directly in a browser. It embeds the styles, script and both
synthetic journeys. No running server, device, network or login is needed. The same
rehearsal opens in a separate tab from the dashboard's Tactical screen. Its static
fixtures are public and contain only simulated observations. The Multi-INT workflow
also publishes the standalone file as the tactical-rehearsal artifact.

The initial view is stopped after the phone warning. **Reset** clears all practice
marks and returns to departure. **Next step** advances the frozen clock. You can also
select any replay point. Moving backward hides observations that have yet to occur.
The simulation keeps its practice marks in tab memory through a simulated restart.
Reloading the page discards them. The underlying Python replay separately exercises
a real temporary SQLite checkpoint, restart, redelivery and duplicate suppression.

| Screen | Try | Expected result |
| --- | --- | --- |
| Now | Pick GPS outage and mark an incident | The mark appears without a position. Home remains unavailable offline. |
| Review | Compare Restart with Reconnect | The phone warning appears once after the stops. The home gate event becomes visible at reconnect with its original time. |
| Patterns | Review the quiet control | Same GPS gap and receiver fault, no scripted concerns. Practice marks never affect the comparison. |
| Evidence | Preview and download the JSON | Only the displayed interval and selected trip are exported. Camera and audio are unavailable. |
| System | Simulate full storage and try a mark | An explicit failure appears. Restore storage and retry to add the mark. |

At **Reconnect**, open **Patterns** to see a separate simulated home camera history
for the preceding 30 days. Of four Tuesdays, three contribute to the 14:00 UTC
median of two arrivals. An incident spans parts of two hours. A camera outage on
another Tuesday leaves only two usable 15:00 samples, below the three required.
An hour affected by both causes counts once, under outages. The fixture assumes
continuous coverage outside its one outage.

Only an authorized private caller should pass incident intervals to
`hour_of_week_baseline`. Even aggregate exclusion counts can reveal incident
timing. This simulation supplies invented intervals. The household baseline,
digests and alerts do not read the owner journal or use practice marks.

The storage drill changes the practice button's behavior only. It cannot measure
device capacity, real disk faults, radio quality or battery life. The interactive JSON
is a simulation snapshot. Use the checksummed replay above for file verification.
No practice action writes to the private journal. The actual owner Journey view
requires connectivity to the local API to confirm a mark.

To check the self-contained edition in Chromium, run
`python tests/dashboard_tactical.py /tmp/Tactical.html` in an environment with
Playwright and Chromium installed. Set `SW_SHOTS` to an existing directory for
screenshots. If the scenario changes, regenerate the dashboard fixture with
`.venv/bin/python scripts/journey_demo.py --fixture > apps/api/signalweave_api/static/tactical.json`.
The journey demo test compares it against the standalone result.
