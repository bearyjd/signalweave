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
| M1 | [Synthetic journey](JOURNEY-REPLAY.md), real temporary owner journal, dropped receipt, private handover, responsive offline UI | GPS reception and real outages on the portable node |
| M2 | [Synthetic fusion](MULTI-INT-FUSION.md), history, timeline, Patterns and Tactical in Chromium | Field accuracy, baseline exclusions and false-positive rates |
| M3 | Eight simulated hours of portable and home radio summaries, invalid samples, queue pressure, restart and recovery | Approved Pico producer, throughput, load and temperature measurements |
| M4 | [Metadata retention and replay](TACTICAL-EVIDENCE.md), overlapping incidents, stale hold recovery, expired replay, failed writes and tamper detection | Masking, encrypted media storage and physical power interruption |
| M5 | [Offline phone handoff](TACTICAL-PHONE.md), interrupted delivery, pending receipts, conflict rollback, authorization, expiry and restore | Native Android app, pairing, permissions and secure background sync |
| M6 | Local SQLite recovery drills and mark commit benchmark | Supervised field trial, deployment, rollback and sign-off |

The eight-hour radio replay advances a simulated clock. The mark benchmark in
`M6-0.log` measures local SQLite commits for 100 scripted marks on the runner.
Neither measures end-to-end hardware performance. Report time spent disconnected,
missing coverage, false alerts per covered hour and per journey, missed scripted
events and duplicates separately during a field trial.

### Repeatability and privacy

The runner ignores inherited SignalWeave configuration, pytest selection settings
and Python assertion suppression. It gives each subprocess 15 minutes. Use a private
output folder. Logs and XML may include diagnostics and local paths. Never publish
the whole directory. The [GitHub workflow](../.github/workflows/tactical-acceptance.yml)
uploads only the stage summary, synthetic HTML and selected synthetic result files
for seven days. It runs on relevant pull requests and supports manual dispatch.
The existing CI workflow runs the broader test suite separately.

### When the device returns

Use [Pi preflight](PI-CHECKLIST.md) and the [installation guide](INSTALL.md)
before any deployment. Record the revision, device inventory, workload, duration,
coverage and failures. Reproduce the marked and quiet journeys with authorized
inputs. Check that a missing source is visible and private reports remain private.
Use [hardware measurements](../research/HARDWARE-BENCHMARKS.md) for physical results
only. Do not infer field readiness from these synthetic checks.
