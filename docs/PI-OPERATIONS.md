# Pi operations (experimental)

To install, update, check or remove a node, follow [Install SignalWeave](INSTALL.md). This page has what lies behind it, the
recovery of the server's database, and the checks for real inputs and long trials.

## How a node is installed

`scripts/pi_deploy.py` runs on the server and sends the edge source, the CA certificate and the node's own password through SSH to
a private directory on the Pi, which is deleted at the end. There `scripts/pi_install.py` works under your own account, in
`~/.local/share/signalweave/<node>`, and never as root.

- **Versions.** Each is a directory in `releases/`, named after its content, with its own Python environment. `current` and
  `previous` are links. A version that ran and whose source was changed is refused, not repaired; one that never ran is made again if it is damaged (below) or its packages do not load. The version before the active one is kept, and
  one that was only staged (`--stage-only`); older ones are deleted after a successful switch.
  A copy that you made of one in `releases/` stays, as does an older version that you gave both a name (`--release`) and `--python`: delete these yourself.
- **Packages.** Installed in the exact versions and hashes of `infrastructure/docker/requirements-vision.txt`, which the container
  image uses too. System packages stay visible, because SoapySDR comes only from there. With `--bundle` or `--wheels`
  they come from a folder, in the same versions and with the same hashes ([Without internet](INSTALL.md#8-without-internet), experimental).
  With `--python` the versions are yours to choose: keep the old interpreter while you may want to roll back.
- **Room.** An install is received in a directory of its own, `.unpacked.…` below the node's, not in `/tmp`, which is often kept in memory. It is
  removed at the end. What a power cut leaves there, with the node's password in it, is cleared before the next install is sent,
  and counts as free space until then. Only what this program marked is deleted. An install by a version before
  2026-12-25 that was cut off has no mark: it goes when the same version is installed again, else delete it from `releases` yourself.
- **A damaged version** that never ran, as after a power cut, is made again by the same command if it still has the
  mark, or has the name that `pi_deploy.py` gives (`src-…`), the same content and settings and nothing of yours beside its files. What you changed or added inside its files and folders cannot be told from damage and is lost. Any other is refused, also each one
  that ran, and a repair never deletes it. `rollback` goes to the one before, or install again with
  `--release <another name>`: with the usual name the same damaged one would be found.
- **With a switch from the dashboard** (`--remote-updates`, experimental): a version counts as one that ran once it has proved itself, not while it is tried.
  While a switch is not finished, both its versions are left alone and `--stage-only` is refused. One that was tried and did not work can be made again.
  A prepared version that has to be made again is not offered until it is whole.
  If an older installer replaced the active version during an unfinished switch, `--stage-only` is refused until the switch unit has run once.
- **Trying a new version.** Its packages are loaded once before it counts as ready. If that fails, or the node would not start with it, it is
  deleted. With `--stage-only` a server that cannot be reached is a note and no reason to stop.
- **Switching.** A version has to load the node's `edge.toml` before it becomes active. If the service does not stay up, the
  version before is started again. `rollback` switches the program only: settings, credentials, the queue and the
  counters are shared.
- **Binding.** The first install fixes the server's address, port and credentials. A later install for another server is refused, and so is
  a changed password without `--replace-credentials`, or a missing `edge.toml`: restore it from your copy.
- **Confirmation.** The install ends well only when the server has confirmed an event that is newer than the start. Exit status 3
  means: installed and running, not confirmed yet. `sensor use` ends with 3 if the node reports that the new device fails.
- **Failures.** A configuration that cannot be used ends the service with status 78 and systemd leaves it off; `status` then says
  why. The log does not, because the reason can repeat a line of `edge.toml`. Other failures use the restart delays of systemd and
  the edge.

Device candidates in `status --json` indicate presence only. Leave adapters simulated until each input is approved. Stop and revoke
a replaced device before you enrol its replacement under a new name.

## Back up and restore the SQLite core

On a server in containers, use [`scripts/server_upkeep.py`](DEPLOYMENT.md#back-up-restore-upgrade-and-roll-back-a-server): it does
these steps, for the accounts, secrets and settings too. This section is for single files and for repair.

Stop **all** core, API and maintenance processes. Use a cleanly closed SQLite database on a trusted
local filesystem. `backup` refuses a `-wal`, `-shm` or `-journal` file beside it. Never delete these to get past the
check: they can hold stored events. Use `recover` instead of `backup`. It reads both and writes one new, verified file.
Use private directories, enough space for the full copy and the installed project interpreter.

```sh
python3 scripts/core_snapshot.py backup /data/core.db /private/snapshots/core-01.db
python3 scripts/core_snapshot.py verify /private/snapshots/core-01.db
python3 scripts/core_snapshot.py restore /private/snapshots/core-01.db /private/recovery/core.db
```

These commands validate SQLite integrity, the weather rollup and the retained audit chain. Compare the
printed tail with a separately retained trusted value to detect truncation. This cannot authenticate a
snapshot from an untrusted source. A core snapshot only contains the core. The accounts are a second file, copied
with the same commands and `--accounts`:

```sh
python3 scripts/core_snapshot.py backup /data/auth.db /private/snapshots/auth-01.db --accounts
```

The copy leaves out sessions, failed sign-ins and API tokens: after a restore everyone signs in again, and tools need new
tokens. It holds password hashes and the keys of second steps: protect it like the original. Handle secrets, configuration and pending edge spools
separately. Restore into isolation with publishing disabled.
Reconcile all subsequent deletions, consent withdrawals, policy and retention changes, pending commands
and queued events before reconnecting anything. If this cannot be done, keep the restore offline.
Apply deletion and expiry rules to every copy, including temporary files left by an abrupt shutdown.
Use encrypted storage and dispose of superseded copies under the same policy as the original.
A killed run leaves a `.sw-copy-*` directory with a copy of the data next to the new file. The next run in the
same place deletes it, unless another run is using it: then it names it. `server_upkeep.py backup` and `upgrade` do so in
all backups of the server beside the new one. If there will be no next run within a day,
delete it yourself: it can hold single taps of a count check, which may not be kept for longer (ADR-0030).

### Database damaged

Signs: core logs `could not store an event` with `database disk image is malformed`, or core or the API does not start.
Core does not acknowledge an event it could not store, so the edges keep it (up to 100,000 events each, then the
oldest are dropped and counted as evicted).

1. Leave the edges running. Stop core, the API and any maintenance process.
2. Copy the whole data directory, including `core.db-wal` and `core.db-shm`, to a private place. Do not repair, vacuum,
   delete or replace the original. Check the disk itself before writing to it again. The `-shm` file matters: only it shows
   whether an unfinished end of the journal was ever confirmed. Without it `recover` has to say `INCOMPLETE`.
3. See if the database is really damaged. This brings the journal (`-wal`) in and verifies the result in a new file. It
   does not change the copy it reads:

   ```sh
   python3 scripts/core_snapshot.py recover /private/copy/core.db /private/recovery/core.db
   ```

   - Exit status 0: the file has everything that the database and its journal held. Point `SW_DB_PATH` at it, start
     the API and core, and stop here. Read the `Note` lines first. If there is no journal and core was not stopped
     cleanly, the journal was lost and the newest events with it.
   - `INCOMPLETE`: the file was written and is sound, but the journal is damaged or its end cannot be read, so a loss cannot be ruled out. Events that core had acknowledged, and
     deletions, withdrawals or retention changes, may be missing, and the edges no longer have the events.
     It is usually still newer than the last snapshot. If you use it, write down the loss, ask the people who handle data
     requests what was deleted or withdrawn since the last snapshot, and do steps 3 to 8 of
     [After a restore](#after-a-restore).
   - `Refused` or `failed`: no file was written. Go on with step 4.
4. Verify the newest snapshots of the core and of the accounts. Go back to an older one if one is refused.
5. Restore to a fresh path (next section). The tool never replaces a file.
6. Work through [After a restore](#after-a-restore) before any edge can reach the restored core.

Events that core had acknowledged after the snapshot was taken and before the damage are lost: the edge erases its copy
on the acknowledgement. How often you take a snapshot sets how much that can be.

### Disk full

The dashboard warns ahead (`disk_low`, under 1 GB by default), and says "The server cannot write to its database" when
it has happened, to anyone who is signed in. Core does not acknowledge what it cannot store, so the edges keep it. Core
reads unhealthy meanwhile, and goes on by itself when there is space. It does not run on for ever: when the retention sweep fails five times in a row (about five minutes, if events are due for
deletion), core exits. With `restart: unless-stopped` (as in `compose.secure.yml`) the container then starts
again and again. That, with `database or disk is full` or `disk I/O error` in the log, points to the full disk and not
to a damaged database.

**Nobody can sign in** while `auth.db` is on the full disk: a sign-in is written there. The page says only that this
is not available now, because it does not tell people who are not signed in what is wrong with the server. A browser that
is signed in already still shows the dashboard, as long as the server can open the database at all. Otherwise work on
the server itself, with the steps below. Signing in works again as soon as there is space, without a restart.

1. Do not delete `core.db`, `auth.db` or any `-wal`, `-shm` or `-journal` file. A `-wal` file holds stored events.
2. Free space outside the data directory first: old logs, unused images, superseded snapshots and `.sw-copy-*`
   directories under your disposal policy.
3. Lowering retention or deleting events does not help at this point: a delete needs space in the journal first, and
   the database file does not shrink afterwards (the space is used again for new events).
4. If nothing can be freed, stop core and the API and write a complete copy to a larger disk. On a full disk even a
   clean stop leaves `core.db-wal` behind with stored events in it, so `backup` refuses. `recover` includes them:

   ```sh
   python3 scripts/core_snapshot.py recover /data/core.db /larger/core.db
   python3 scripts/core_snapshot.py recover /data/auth.db /larger/auth.db --accounts
   ```

   At `INCOMPLETE` or `Refused` go on as for a damaged database. Otherwise point `SW_DB_PATH` and `SW_AUTH_DB` at the new
   files and start again. Keep the old files until the new ones have run for a while.
   If the dashboard refused a request meanwhile, it may have been done all the same: look before you repeat it. After a
   deletion, the deleted rows can stay in the `-wal` file until core's next sweep that succeeds (at most an hour later).
5. When core stores again, watch the backlog of every node in the dashboard until it is zero. A backlog of zero does
   not mean that nothing was lost: a node that had to drop events is listed under "Worth a look" with the number, for
   7 days.

### A node's own disk

The edge does not stop when its spool cannot be written or is damaged. The dashboard shows it to operators.

- **Full, or not writable.** New events are held in memory, at most 5,000 or 16 MB, and sent from there. When more
  arrive the oldest are dropped and counted as lost. Free space on the node; the edge tries again every 5 seconds and
  writes the held events to the spool. Do not restart it before that: events that are only in memory are lost with the
  process. A normal stop counts them, a power cut does not.
- **Damaged.** At its start the edge looks at the whole spool. If the file or one waiting row is
  damaged, it moves the file aside as `<spool>.damaged-1`, `-2` and so on (mode 0600, with its `-wal` and `-shm`), starts a new spool and goes on. It deletes and overwrites none of them. Undelivered events in the old file are
  not sent. To look for them, copy the file together with its `-wal`, under matching names, because the newest events may
  be only in there, and run `sqlite3 <copy> .recover`. A name that ends in `-part` is a file whose `-wal` has yet to
  follow: let the edge start once before you copy it. The file holds readings, possibly with
  presence and location, which no retention or withdrawal reaches: delete it as soon as nobody needs it, under your disposal
  policy. The edge deletes it itself 30 days after it set it aside, and says so in its log. It counts the time it runs, and
  at most one day for each start, so a node that was off keeps it longer (docs/PRIVACY.md, Limits). If you want the events
  longer, copy the file to another name or place, and delete that copy yourself. After ten such files the edge holds events
  in memory only, until some are removed or reach their 30 days: replace the disk or memory card.

### After a restore

1. Restore the core and, if needed, the accounts, each to a new path. Leave the replaced files where they are.

   ```sh
   python3 scripts/core_snapshot.py restore /private/snapshots/core-01.db /private/recovery/core.db   # for a copy that runs elsewhere, add --pause-alerts
   python3 scripts/core_snapshot.py restore /private/snapshots/auth-01.db /private/recovery/auth.db --accounts
   ```
2. List what was deleted, withdrawn or changed after the snapshot. The second file is the replaced database (damaged
   or with its `-wal` file is fine, it is only read) or a saved answer of `/api/audit?limit=2000`.

   ```sh
   python3 scripts/core_snapshot.py changes /private/snapshots/core-01.db /data/core.db
   ```

   The list names no user, node, sensor or zone. `INCOMPLETE` and exit status 1 mean that something may be missing from
   the list, for example because the journal is damaged: then ask the people who handle data requests, and keep the
   restored core offline if that cannot be settled. Also read the last `Note`. It says how far the audit source
   reaches. If core ran much longer than that, the journal or the end of the file is gone, which the tool cannot see.

   To repeat a deletion you need its limits. `--full` adds each whole record, with the sensor, the zone, the user who
   did it, and the withdrawn device. Only an admin may run or see it; do not keep its output.

   ```sh
   python3 scripts/core_snapshot.py changes /private/snapshots/core-01.db /data/core.db --full
   ```
3. Point `SW_DB_PATH` and `SW_AUTH_DB` at the restored files. Start **only the API**, with core stopped. Nothing
   can arrive yet.
4. Compare the account list with the people who should have access. A restored account database brings back deleted
   accounts, old roles and old passwords. What was changed since is in the audit log of the replaced core database as `account.*` (made,
   deleted, new password, role, signed out, limited to places, which places) and `auth.password_*` (chosen or changed by the person), but only what this version recorded: the dashboard changes nothing without a record, and the command says each time whether there is one. The reverse can be: a change in the dashboard is recorded just before it is saved, so if the disk was full or the server stopped just then, the record is of a change that did not happen. The accounts file says what is so. Compare by hand all the same. It has no API tokens. Make new
   ones. A copy made by an older version can still have some: revoke them. Second steps at sign-in, recovery codes and the
   rule are those of the copy, and so is which accounts see only some places (one that was limited since sees everything again): recovery codes used since are good again, so everybody makes new ones, and somebody who changed
   the phone since needs the old one, or [Lost phone](DEPLOYMENT.md#lost-phone). A copy from before a second step was turned on has none.
5. Set the retention days again first. Then repeat each listed deletion with the same range and limits, and set or clear
   the consent deadlines. For `types with one prefix` the audit log does not keep the prefix, not even in the full record:
   ask the user named there, or else delete every type in that range. For a withdrawn device,
   forget the events of its presence sensor up to the time listed.
6. Check the audit chain in the dashboard, then start core. The edges deliver what they kept, each event once.
7. When every backlog is zero, count the deleted ranges again. An event that had waited at an edge can fall into one.
8. Take a new snapshot. Dispose of the damaged original and superseded copies under your policy.

### Rehearse it

```sh
python3 scripts/recovery_drills.py
```

This plays a full, a damaged and a killed core database, an edge killed while it writes, one whose spool is full,
cannot be written or is damaged, a backup without enough
space and a whole restore, on temporary files with synthetic data. It prints one line per drill with the number of events offered,
acknowledged, stored and missing, and exits 1 if an acknowledged event is missing. It needs the `api` and `dev`
extras, takes under a minute on an idle machine and touches no installed service. Events that stay in a damaged spool are not acknowledged, so they do not count as missing. A full
disk is played with limits on the file size. A power cut, containers and a Pi are not covered.

## Saved alerts

Open **Needs attention → Saved alerts** on the Overview. An operator or admin adds a rule about an activity (an event in a
zone or anywhere, on chosen days and hours of the site's time zone) or about system problems. Rules are kept on the server
and are the same for everyone who may see them. An account that is limited to places sees only the rules that can be about its
places, matched with what was seen there, and cannot change them (experimental, ADR-0041): it has no *Needs attention*,
and **Saved alerts** is a card of its own on its Overview. While a signed-in dashboard is open on any view, a rule that matches shows
one banner, at most once per cooldown. Quiet hours hold the banners back, not the matches.

**Alert history** lists what the rules match in the stored data, also from when no dashboard was open. An entry goes when its
events are deleted or expire. System problems that are over are listed only for as long as healthy reports are kept (the
standard retention): without them a short fault cannot be told from a long one, and the page says from when on it can tell.
Ignored issues and planned maintenance raise no banner. An event that arrives more than 24
hours late is in the history only. A reload shows the banners of the current cooldown again.

With no page open, nobody is told, unless an admin set up [sending](ALERTS.md) to an address or by mail on the site's network. Check the time of the last check if the banner area
says that alerts could not be checked. A rule about a zone that no sensor reports any more says so and cannot match until it is
edited.

## Reconcile every event of an installed node (experimental)

`scripts/pi_reconcile.py` checks, event by event, that what a node queued is what the server holds. Run it on the
computer that runs the server's containers, with SSH access to the Pi. `--container` is core's container (`podman ps`,
or `--engine docker`). SQLite core only: a container whose `SW_DB_PATH` is a PostgreSQL address is refused. `window` and
`restarts` were each run on one Pi 5 (2026-12-28, [benchmark log](../research/HARDWARE-BENCHMARKS.md)).

```sh
NODE="--host user@pi.local --node garden --container signalweave_core_1"
python3 scripts/pi_reconcile.py $NODE window --hours 24                 # once, over the last 24 hours
python3 scripts/pi_reconcile.py $NODE watch --seconds 259200            # in rounds, over a run of 72 hours
python3 scripts/pi_reconcile.py $NODE restarts --count 10               # restarts the node's service 10 times
```

For each row of the node's spool it compares what core answered with what core holds, or with the reason core recorded
for refusing it. It also reports rows still waiting, events core holds that the spool never had, the losses the node
counted, its starts, and stretches without any event (`--gap`, 420 s). The result is JSON. The exit status is 0 if
every event is accounted for, 1 if something is unexplained or was lost, 3 if it cannot be decided, and 2 if it could
not be run.

**Exit 0 does not mean that the run was unbroken.** It says that what the node queued is in core or has a recorded
reason. Stops and restarts show in `gaps`, `starts_reported`, `unclean_starts` (of the last 20 starts the node keeps)
and `service_auto_restarts_since_manual_start` (systemd's count, which starts again when the service is started or
restarted by hand). A service that is not active at the end makes the result "cannot be decided".

- `window` and `watch` change nothing. `restarts` restarts the node's service and nothing else: use it on a trial node,
  or when a few short breaks do no harm. It waits for core to hold each start report before the next restart. It reads
  core before the first restart. If a restart cannot be made or checked, it makes no more and reconciles what there is.
- The node keeps only its newest 10,000 finished rows. A window that reaches back further than the spool does, because
  rows were trimmed or because the install is younger, is "cannot be decided", never a pass. For a long or busy run
  start `watch` at its beginning and leave it running. It keeps nothing on disk. A round that fails is skipped, and
  the reads that close the run are tried 10 times, 30 s apart; if they all fail, the run's result is lost.
- Data deleted on the server during the window (for `watch`: at any time during the run), or removed by retention in a
  window of more than a day, makes missing events "cannot be decided".
- If the node's loss totals fell or its install number changed, they were counted from zero again: what is counted
  since is reported as lost, and otherwise the result is "cannot be decided". A reset that no status report shows
  cannot be seen.
- What a node never queued cannot be seen, except through its own loss counts.
- No payload is read except the counters of the node's status reports, so no position, address or serial number is in
  the output. Event ids are.

## Measure the spool's writes on the Pi (experimental)

`scripts/bench_spool.py` (benchmark B8) writes synthetic events through the edge's own spool in a new directory in the
home directory, then removes it. It does not open the node's spool, but it shares the disk and the processor with it.

```sh
ssh user@pi.local 'python3 -B - --release ~/.local/share/signalweave/garden/current' < scripts/bench_spool.py
```

It prints events a second, time per event, the largest size of the write-ahead log and of the file, the bytes written
to the disk, and events lost. `--rate 10` offers ten events a second instead of as many as the disk takes. Run once on a
Pi 5 with an SD card (2026-12-28, [benchmark log](../research/HARDWARE-BENCHMARKS.md), B8).

## Commission the inputs (experimental)

Run these from a checkout of SignalWeave on the Pi, in a Python that has the packages, after
`export PYTHONPATH=packages/event-schema:packages/plugin-sdk:apps/edge:adapters/gps:adapters/sdr:adapters/vision`.
The node's service is `signalweave-edge-<node>`. Stop the user service before opening a camera or radio it owns.
These commands require explicit local execution.

```sh
python3 scripts/pi_inputs.py gps --seconds 30
timeout 45 python scripts/pi_inputs.py camera --sensor cam --config /private/edge.toml --seconds 30
python3 scripts/sdr_rate_check.py --strict --msps 1
```

The GPS check queries loopback gpsd and reports only the mode and elapsed time to the first fix seen
during this check. A PPS device and synchronized system clock do not establish GPS lock or PPS discipline.
Measure reference offset and jitter separately under sky view.

The camera check requires an approved local camera entry. It applies the configured masks before
comparing coarse contrast against the first usable view in memory. Nothing is saved. A displacement,
weak match or low texture requires manual inspection of masks and zones. Verify the starting view
yourself. The check cannot detect movement before it starts, and moving foreground objects may trigger
review. No automatic recalibration occurs. Never start a second camera reader to check a live service.

Run the strict radio check at each intended rate. Failure, repeated samples, overflow or an incompatible
driver stack means leave the adapter simulated and inspect the host library, FPGA and plugin versions.
A clean Soapy read cannot measure missing timestamps. On the tested xA9, 30 MSPS overflowed in four strict Soapy checks despite a clean native benchmark.
Keep that rate disabled for this adapter. See the [measurement record](../research/overnight/20261221-operations/ENDURANCE.md).
Use the separate receive-only metadata continuity
test and known-input calibration before relying on rates or absolute levels.

## Optional LAN announcement

Manual addressing remains the default. On a trusted LAN with Avahi installed and a broker certificate
covering the server's local name, run `python3 scripts/pi_discovery.py publish --port 8883` on the server
in the foreground. This discloses the presence of the service and its port to that LAN. Stop it with
Ctrl-C. On the provisioning machine run `python3 scripts/pi_discovery.py check --broker broker.local`
using the independently supplied local name. A matching advertisement can be forged. The check only
confirms an announcement exists. It never selects a destination, copies credentials or establishes
trust. Use the same manually approved address and CA with the regular deployment command.

## Monitored trial (experimental)

Use a dedicated Linux Pi, a private output directory with at least 2 GiB free, working vcgencmd,
local gpsd and the matched receive-only radio environment. Keep normal hardware readers stopped.
Only run the camera part with an approved local YOLOX configuration including all masks and no preview.
Run the radio check first. A short example follows.

```sh
timeout 660 python scripts/pi_trial.py --out trial.jsonl --seconds 600 --msps 1 --camera-config approved.toml
```

The child polls the physical adapters without publishing their events. The parent checks temperature,
power flags, disk and worker progress every five seconds. It records counts, peak poll time and memory,
never the frames, GPS positions or RF samples. Review the final completion marker **and** process exit
status. Missing monitoring, input stalls, radio flags or dropped queued events fail the trial. Camera
counts describe captured frames and emitted transitions. They cannot measure accuracy.

For a separate synthetic TLS delivery stream, run this on the workstation against the trial core.

```sh
python3 scripts/pi_delivery_check.py --node garden --host user@pi.local --container trial_core_1 --seconds 600
```

The checker compares acknowledged spool IDs with the server while rows are still within retention.
It reports aggregate counts only. It requires overlapping checkpoints, a draining queue and fresh spool
activity during timed tests. Allow at least one reporting interval. The zero-duration final
snapshot can verify an idle spool. A checkpoint includes rows present at startup. An ID never observed in the
spool cannot be verified. Stop the hardware test if delivery verification fails. Stop the test service
and repeat the delivery check with zero duration for the final snapshot. Preserve failed logs. Only
after a clean rehearsal proceed to 24 hours and then 72 hours, in sequence, with fresh output paths.
Do not count a stopped run as successful.

For unattended runs, also pass `--heartbeat /private/trial.alive` to the sensor process. Have the
workstation touch that file on the Pi only after each successful delivery and disk check, at least
once a minute. A missing, future-dated or older-than-150-second file stops the sensor run locally,
including when SSH is unavailable. The completion marker belongs to the local sensor trial only.
Check that the independent delivery monitor also succeeded for the entire interval.
