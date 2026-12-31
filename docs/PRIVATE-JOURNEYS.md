# Private journey journal

Experimental, disabled by default. Use this journal to mark incidents without a GPS fix,
record a phone warning, and bring offline reports into one private review. It stores no
route coordinates, audio, images or device identifiers. Optional GPS processing uses positions in memory. The buttons record what you report.
They do not scan nearby radios, verify a warning, contact anyone or control other sensors.

## Set up one owner

Use a dedicated existing administrator account on the API host. Work as the OS user
running the API, with the project dependencies installed. Keep the journal outside the
household data, backups and web root, on a private encrypted volume. The example assumes
the account is named owner and SW_AUTH_DB already points to the API's auth database.
Run from the checkout.

```sh
export PYTHONPATH=packages/event-schema:packages/plugin-sdk:packages/analytics:apps/api
install -d -m 700 "$HOME/.signalweave-private"
export SW_JOURNEY_DB="$HOME/.signalweave-private/journal.db"
.venv/bin/python -m signalweave_api.journeys "$SW_JOURNEY_DB" init --auth "$SW_AUTH_DB" --owner owner
```

Pass SW_JOURNEY_DB to the API process and restart it. Use HTTPS or loopback for the
dashboard. Only the bound administrator's interactive session gets the Journey tab and
GET/POST /api/journey. Other admins and API tokens cannot read it. A password reset,
account replacement or demotion disables access. After verifying the original owner
in person, the local operator can bind the new credentials for the same name.

```sh
.venv/bin/python -m signalweave_api.journeys "$SW_JOURNEY_DB" rebind --auth "$SW_AUTH_DB" --owner owner
```

Never rebind a recycled username to a different person. Anyone controlling the OS user
or the journal files can bypass application access controls. SQLite and transfer files
here are plaintext. Protect the host, terminal output, browser and removable media.

## Record and review

Start a journey, pause and resume it, then end it explicitly. State survives restart.
A pause leaves manual marks available. It has no effect on residential monitoring.
Urgent marks and reported travel affect the current review from the start of this
journey, including paused periods. Older warnings stay in the 72-hour list only.
A nearby scan is informational. Missing observations cannot establish safety.
If a direct report loses its acknowledgement, **Retry same report** reuses the
request ID for up to five minutes in the current Journey tab. If the original
write succeeded, the retry confirms the existing entry. If the original never
arrived, the server records the retry time. Dismiss clears the retry without
changing saved reports. Leaving Journey, signing out or reloading clears it too.
This is an in-memory retry only. Check the timeline before making a new mark.
For unconfirmed controls or imports, refresh before trying again. Concurrent
controls with an outdated revision are refused.

## Optional local GPS worker

Experimental on Linux. Leave this off for manual-only operation. Use a portable host
with the private journal on its local disk and one trusted owner receiver already
served by gpsd on loopback. The worker subscribes to gpsd and never opens a device.
Use a single position source. Do not run against a shared network filesystem.
The worker and the API must use the same file and clock for dashboard updates.
A separate offline journal can run the worker alone. Report handoff excludes GPS.

Create a private file named home.json in the protected directory above with permissions
0600. It must contain only lat and lon in decimal degrees and radius_m from 30 to 5000.
This synthetic example shows the format. Keep actual coordinates out of version control,
shell arguments, backups and the household settings.

```json
{"lat": 0.0, "lon": 0.0, "radius_m": 50}
```

Once the operator has configured the home area, start the foreground worker from the
checkout using the same OS account and journal as above.

```sh
export PYTHONPATH=packages/event-schema:packages/plugin-sdk:packages/analytics:apps/api:adapters/gps
.venv/bin/python -m signalweave_api.journey_gps "$SW_JOURNEY_DB" --home "$HOME/.signalweave-private/home.json"
```

A second worker on the same file refuses to start. Stop with Ctrl-C. The worker can
open and close journeys without the dashboard. It does not activate media recording,
transmission or notifications. A manual start needs no fix. Otherwise an idle, armed
journal starts after 30 seconds above 0.8 m/s with displacement exceeding both
position errors combined. Starting automatically also works with no initial home fix.

- Departure needs 30 seconds with the uncertainty circle entirely outside the radius
  plus 20 m. Returning requires the circle entirely inside the radius and speed below
  0.5 m/s continuously for ten minutes. A gap or ambiguous fix resets the return timer.
  Automatic closure leaves the next start armed. End manually before moving the home area.
- Pause stops GPS processing on the next worker cycle and rejects any racing update.
  Resume needs a new fix. Marks remain available. Manual end suspends automatic starts
  indefinitely until an explicit start. This also applies across worker restarts.
- The dashboard refreshes every ten seconds and shows up to 512 recent coverage
  intervals. A fix older than 15 seconds is stale. A manual mark or imported report
  receives a segment only inside a recorded interval. A live mark may have to wait for
  the next fix. Two marks in different segments of one trip prompt review. This cannot
  establish a common cause or identify anyone.
- A restart preserves the active segment, confirmed stop and departure, then starts
  new dwell timers and a new coverage interval. A disconnected worker cannot fill gaps.
  Keep the clock synchronized. Local coverage and reports expire after 72 hours on
  successful cleanup. Current controls and minimal trip state persist until closure.
  The home file remains until the operator removes it.

Stop the worker before disabling or restoring the journal. Removing the API setting alone
does not stop a separately running worker. These are synthetic and loopback test results.
Real GPS accuracy, multiple receivers, background service supervision and phone fallback
remain unverified.

## Bring in offline reports

On an offline computer use the same checkout, dependencies, private directory and
PYTHONPATH. This example creates a separate local journal with no web access.
Use a synchronized UTC clock. Run init only once and use a new folder per export.

```sh
localdb="$HOME/.signalweave-private/offline.db"
.venv/bin/python -m signalweave_api.journeys "$localdb" init
.venv/bin/python -m signalweave_api.journeys "$localdb" mark
.venv/bin/python -m signalweave_api.journeys "$localdb" travel
.venv/bin/python -m signalweave_api.journeys "$localdb" show
.venv/bin/python -m signalweave_api.journeys "$localdb" handoff "$HOME/.signalweave-private/transfer-1"
```

Other local commands include start, pause, resume, end, nearby and distress. Handoff
copies only locally authored reports. It leaves the original journal and control state
in place. Use trusted media and select each reports file under **Journey → Import
offline reports**. Each file carries up to 64 reports with original UTC times and
random request IDs. Files have no signature. Import only files you produced yourself.
Review saved, duplicate and expired totals before deleting transfer copies. Future
timestamps, unknown fields and conflicting IDs reject the whole file. No automatic
pairing, GPS transfer, authenticated source proof or background replication is provided.

## Limits and removal

Up to 4,096 entries fit. Imports and nearby scans stop at 3,968, leaving space for
manual actions. The last slot is reserved for ending a journey. Full storage or disk
failure can prevent saves. Check for confirmation. Each successful journal transaction
prunes entries at least 72 hours old and minute-level read counts. The API also runs
periodic cleanup. A stopped or offline instance retains data until the next successful
transaction. The current state and revision persist, with a start time until closure.
Private entries stay separate from household history, exports and deletion controls.

To disable, remove SW_JOURNEY_DB and restart the API. To erase, stop all users of the
file, remove the private database and its SQLite sidecars, and remove copies on every
device and backup. Restoring a copy or reimporting a recent file may restore entries.
There are no evidence holds or remote deletion in this journal.

## Local checks on 2026-12-29

The targeted SQLite regression run passed 425 tests. The final focused run passed 12
tests, including two offline marks, a phone travel report, an urgent mark, repeat
import, household export isolation and password recovery. The private journal mutation
check detected 194 changes with two equivalent reorderings. Independent review led to
credential recovery, current-trip warning isolation, reserved capacity and an ownership
check inside the journal transaction.

Chromium exercised tests/dashboard_journey.py on a disposable simulated server with a
fresh admin-bound journal and a secondreader viewer. Never use this script against
real data. The general browser suites passed 261 state checks and 834 smoke checks.
The staged-version challenge and prior-day viewer history lacked fixtures. No hosted
CI or field trial was run for this increment.
