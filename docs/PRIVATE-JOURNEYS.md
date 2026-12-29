# Private journey journal

Experimental, disabled by default. Use this journal to mark incidents without a GPS fix,
record a phone warning, and bring offline reports into one private review. It collects no
coordinates, audio, images or device identifiers. The buttons record what you report.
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
If a save is unconfirmed, refresh before trying again. Concurrent controls with an
outdated revision are refused. Direct retries with the same request ID deduplicate
within the retained history. A new button press creates a new request.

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
