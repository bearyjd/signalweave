# Tactical acceptance while away from the device

Run the synthetic checks from a checkout with Python 3.11+, Node.js, the project's
API, MQTT, vision and development extras, Playwright and its Chromium headless shell.
The GitHub workflow installs these dependencies. The checks themselves use local
fixtures, disposable SQLite stores, an in-process API and loopback test servers.
They do not require a plugin checkout or reach out to a deployed device.

```sh
.venv/bin/python scripts/tactical_overnight.py --out /tmp/signalweave-night-01
```

Use a new directory each time. Open `Tactical.html` in that directory to rehearse
without a server. See [Journey replay](JOURNEY-REPLAY.md#interactive-tactical-rehearsal)
for the controls. To use a different Python with Playwright and the API dependencies,
pass `--browser-python /path/to/python`. The project interpreter still runs pytest.

## Interpreting results

Read `report.json` first. Each completed stage lists the software result, pytest
counts, failed check filenames and the next field or implementation requirement.
`complete` means the runner reached the end. Check each stage and the exit code for
success. A failed command, timeout, skipped test, absent test report or failed test
fails the stage. Later stages still run. Browser checks and CLI exercises are
additional to the pytest counts.

| Stage | Software exercised | Still requires separate acceptance |
| --- | --- | --- |
| M0 | Pinned dependencies, lint, event pipeline and privacy boundaries | Inventory and installation-specific checks |
| M1 | [Synthetic journey](JOURNEY-REPLAY.md), GPS fallback rehearsal, temporary owner journal, SQLite storage limits, dropped receipt, private handover, responsive offline UI | GPS reception and real outages on the portable node |
| M2 | [Synthetic fusion](MULTI-INT-FUSION.md), history, timeline, Patterns and Tactical in Chromium | Field accuracy, baseline exclusions and false-positive rates |
| M3 | Eight simulated hours of portable and home radio summaries, per-node missing intervals, invalid samples, queue pressure, restart and recovery | Approved Pico producer, throughput, load and temperature measurements |
| M4 | [Metadata retention and replay](TACTICAL-EVIDENCE.md), overlapping incidents, stale hold recovery, expired replay, failed writes and tamper detection | Masking, encrypted media storage and physical power interruption |
| M5 | [Offline phone handoff](TACTICAL-PHONE.md), interrupted multi-page delivery, pending receipts, conflict rollback, authorization, expiry and restore | Native Android app, pairing, permissions and secure background sync |
| M6 | Journey scorecard, local SQLite recovery drills and mark commit benchmark | Supervised field trial, deployment, rollback and sign-off |

The eight-hour radio replay advances a simulated clock. The mark benchmark in
`M6-0.log` measures local SQLite commits for 100 scripted marks on the runner.
Neither measures end-to-end hardware performance. Report time spent disconnected,
missing coverage, false alerts per covered hour and per journey, missed scripted
events and duplicates separately during a field trial.

### GPS fallback rehearsal

M1 writes `gps-fallback.json` with elapsed seconds and source decisions only.
This separate simulation uses invented, synchronized ten-second slots and two
independent `PortableGPS` validators. The phone must be both paired and enabled
in the fixture. Neither flag establishes real device trust.

- Prefer gpsd. A missing scheduled fix leaves a gap. After more than 15 seconds
  without a valid primary fix, a valid phone fix can supply the next slot.
- Compare fixes only at the exact slot time. If their distance exceeds their
  combined accuracy radii, withhold both. The mark at 60 seconds has no segment.
- During fallback, require three consecutive usable primary slots without
  disagreement. A stale or duplicated timestamp cannot advance this count.
  The handover slot clears motion and dwell so the next source starts fresh.
  Disabling phone access while using it also breaks continuity.

These thresholds exercise one conservative replay policy. Production gpsd,
the private journal and Android behavior are unchanged. Physical pairing,
clock skew, GPS reception and background service behavior still require testing.

### Owner journal storage pressure

M1 runs `tests/test_private_journey_api.py` against a disposable owner journal.
A test-only trigger requests another page allocation after a mark is inserted.
The request connection caps database growth at its current page count, causing
SQLite to return `SQLITE_FULL` without filling the host disk.

Both a direct owner mark and a two-report phone handoff must return HTTP 503
without a save receipt. A fresh read must show the prior entries and review,
and the journal must pass its integrity check. Once the pressure is removed,
retrying the same IDs saves each report once. This covers SQLite rollback and
API acknowledgement. Physical disk exhaustion and power loss still need field tests.

### Reading the M6 journey scorecard

The runner scores the actual M1 `trip/review.json` and publishes only aggregate
outcomes in `scorecard.json`. These are regression checks on two scripted trips.
They cannot estimate field accuracy.

- One quiet control should have routine urgency with no reasons. One marked
  trip should request review for the phone warning and marks in separate segments.
  A missing or repeated reason fails that expectation.
- Three unique reports must match the original ID, kind and time. The warning
  retry at 550 seconds must preserve the original 540-second observation.
- Both trips must show the independent home gate opening at 14:05:20 UTC.
  This is distinct from the traveler returning home.
- Both marks must explicitly report missing camera evidence and disabled audio.
  Omitting a source or claiming footage exists fails the check.

A mismatch writes a failing scorecard and fails M6. A missing or non-synthetic
trip fails without publishing a scorecard. Two metrics remain `null` even when
the checks pass. The gate event supplies no covered home hours, and final
review snapshots provide no log of notification emissions. Measure both
before reporting a home false-alert rate or duplicate review count.

### Reading the M3 radio report

In `radio/report.json`, `summary_availability` reports home and Pico separately.
Each simulated node owes one summary at each scheduled UTC minute. A slot counts
once if at least one valid band-power reading arrived with that timestamp.
Diagnostics alone leave it missing. These are point observations. The replay
makes no claim about reception between them.

The fixture supplies all 480 home slots. Pico supplies 424 and misses 56 across
48 intervals. Each interval includes `since` and excludes `until_exclusive`.
Read `slot_causes` in minute order. For example, the 08:35–08:37 UTC gap has
a stale reading followed by a future timestamp. An unexplained absence is
`no_summary`. At 08:45 the queue drops six offers but delivers 64 usable
readings for one slot. Check `drops_by_reason` for offer losses separately.

### Repeatability and privacy

The runner ignores inherited SignalWeave configuration, pytest selection settings
and Python assertion suppression. It gives each subprocess 15 minutes. Use a private
output folder. Logs and XML may include diagnostics and local paths. Never publish
the whole directory. The [GitHub workflow](../.github/workflows/tactical-acceptance.yml)
uploads only the stage summary, aggregate scorecard, synthetic HTML and selected synthetic result files
for seven days. It runs on relevant pull requests and supports manual dispatch.
The existing CI workflow runs the broader test suite separately.

### When the device returns

Use [Pi preflight](PI-CHECKLIST.md) and the [installation guide](INSTALL.md)
before any deployment. Record the revision, device inventory, workload, duration,
coverage and failures. Reproduce the marked and quiet journeys with authorized
inputs. Check that a missing source is visible and private reports remain private.
Use [hardware measurements](../research/HARDWARE-BENCHMARKS.md) for physical results
only. Do not infer field readiness from these synthetic checks.
