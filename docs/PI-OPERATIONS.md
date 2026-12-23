# Pi operations (experimental)

Use a dedicated, unprivileged Linux account with a user systemd manager, Python 3.11 or later,
a verified SSH host key and working key-based login. For startup before login, have the administrator
enable lingering for this account. Check the server clock, name in the TLS certificate and broker
reachability. Use [Deployment](DEPLOYMENT.md) for the secure server and enrollment. Assign one unique
node per device. Stop and revoke a replaced device before enrolling its replacement under a fresh name.

## Provision

From a trusted checkout, with the administrator's already enrolled node directory on the workstation,
run the following example after substituting the actual addresses and paths.

```sh
python3 scripts/pi_deploy.py --host user@pi.local --node garden --release v1 \
  --broker broker.local --credentials /private/server/secrets --python /home/user/sw-venv/bin/python
```

The command sends the edge source, CA certificate and garden.password through SSH. Omit
`--credentials` for upgrades. Remote commands stay off. The existing interpreter must provide
paho-mqtt 2 and jsonschema 4.20 or later. Omit `--python` for a new per-release environment inheriting
system packages. Add `--wheels /absolute/path/on/pi` for a trusted offline wheel directory with all
dependencies. Use a separate interpreter for each dependency change so that rollback retains the old one.
The service uses the system Python to launch the installer. It installs no OS packages.

Add `--stage-only` to prepare and validate files without switching services. Repeat without it to activate.
The first stage binds the broker and credentials.
The installer checks that binding on startup and rollback. Restore a missing policy from a trusted
copy before upgrading. Reinstalling an enrolled node will not recreate a missing policy. Keep the directory private. If interrupted, inspect the
incomplete release and retry with a new version name. Do not remove the spool or the current or previous release.

## Check and recover

On the Pi, substitute your assigned node name throughout.

```sh
cd ~/.local/share/signalweave/garden
python3 -I current/scripts/pi_install.py status --node garden
systemctl --user status signalweave-edge-garden
journalctl --user -u signalweave-edge-garden -n 30
```

Device candidates indicate presence only. Verify account permissions, a fresh simulated report on the
authenticated dashboard, one node instance, correct source and a draining backlog. A running unit alone
cannot establish delivery. Leave all adapters simulated until each input is explicitly approved. Use the
first-run instructions in [Deployment](DEPLOYMENT.md) with this directory's edge.toml and the installed
edge packages. Keep masks and zones under operator control. Restart after edits. A configuration error
exits 78 and requires correction and a manual restart. Other failures use systemd and edge restart delays.

To upgrade, rerun the deploy command with a fresh version name. A failed startup check attempts to restart
the prior release. If later delivery checks fail, restore the previous release on the Pi.

```sh
python3 -I current/scripts/pi_install.py rollback --node garden
```

Check the dashboard again. The rollback switches code only. Configuration, credentials, instance counter
and spool remain shared. Back up policy separately before incompatible edits. Each start advances the
persistent instance counter. For retirement, drain pending events, disable the unit with
`systemctl --user disable --now signalweave-edge-garden`, run
`python3 scripts/init_secrets.py /private/server/secrets --revoke garden` on the server and restart
the broker. Follow the site's deletion and withdrawal policy for remaining data and backups.

## Back up and restore the SQLite core

On a server in containers, use [`scripts/server_upkeep.py`](DEPLOYMENT.md#back-up-restore-upgrade-and-roll-back-a-server): it does
these steps, for the accounts, secrets and settings too. This section is for single files and for repair.

Stop **all** core, API and maintenance processes. Use a cleanly closed SQLite database on a trusted
local filesystem. `backup` refuses a `-wal`, `-shm` or `-journal` file beside it. Never delete these to get past the
check: they can hold stored events. Use `recover` instead of `backup`. It reads both and writes one new, verified file.
Use private directories, enough space for the full copy and the installed project interpreter.

```sh
python scripts/core_snapshot.py backup /data/core.db /private/snapshots/core-01.db
python scripts/core_snapshot.py verify /private/snapshots/core-01.db
python scripts/core_snapshot.py restore /private/snapshots/core-01.db /private/recovery/core.db
```

These commands validate SQLite integrity, the weather rollup and the retained audit chain. Compare the
printed tail with a separately retained trusted value to detect truncation. This cannot authenticate a
snapshot from an untrusted source. A core snapshot only contains the core. The accounts are a second file, copied
with the same commands and `--accounts`:

```sh
python scripts/core_snapshot.py backup /data/auth.db /private/snapshots/auth-01.db --accounts
```

The copy leaves out sessions and failed sign-ins, so everyone signs in again after a restore. It holds
password hashes: protect it like the original. Handle secrets, configuration and pending edge spools
separately. Restore into isolation with publishing disabled.
Reconcile all subsequent deletions, consent withdrawals, policy and retention changes, pending commands
and queued events before reconnecting anything. If this cannot be done, keep the restore offline.
Apply deletion and expiry rules to every copy, including temporary files left by an abrupt shutdown.
Use encrypted storage and dispose of superseded copies under the same policy as the original.
A killed run leaves a `.sw-copy-*` directory with a copy of the data next to the new file. The next run names it and
does not delete it. Remove it yourself once no other copy is running.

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
   python scripts/core_snapshot.py recover /private/copy/core.db /private/recovery/core.db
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
   python scripts/core_snapshot.py recover /data/core.db /larger/core.db
   python scripts/core_snapshot.py recover /data/auth.db /larger/auth.db --accounts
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
  presence and location, which no retention or withdrawal reaches: delete it when nobody needs it, under your disposal
  policy. After ten such files the edge holds events in memory only, until some are removed: replace
  the disk or memory card.

### After a restore

1. Restore the core and, if needed, the accounts, each to a new path. Leave the replaced files where they are.

   ```sh
   python scripts/core_snapshot.py restore /private/snapshots/core-01.db /private/recovery/core.db
   python scripts/core_snapshot.py restore /private/snapshots/auth-01.db /private/recovery/auth.db --accounts
   ```
2. List what was deleted, withdrawn or changed after the snapshot. The second file is the replaced database (damaged
   or with its `-wal` file is fine, it is only read) or a saved answer of `/api/audit?limit=2000`.

   ```sh
   python scripts/core_snapshot.py changes /private/snapshots/core-01.db /data/core.db
   ```

   The list names no user, node, sensor or zone. `INCOMPLETE` and exit status 1 mean that something may be missing from
   the list, for example because the journal is damaged: then ask the people who handle data requests, and keep the
   restored core offline if that cannot be settled. Also read the last `Note`. It says how far the audit source
   reaches. If core ran much longer than that, the journal or the end of the file is gone, which the tool cannot see.

   To repeat a deletion you need its limits. `--full` adds each whole record, with the sensor, the zone, the user who
   did it, and the withdrawn device. Only an admin may run or see it; do not keep its output.

   ```sh
   python scripts/core_snapshot.py changes /private/snapshots/core-01.db /data/core.db --full
   ```
3. Point `SW_DB_PATH` and `SW_AUTH_DB` at the restored files. Start **only the API**, with core stopped. Nothing
   can arrive yet.
4. Compare the account list with the people who should have access. A restored account database brings back deleted
   accounts, old roles and old passwords, and the audit log does not record those changes.
5. Set the retention days again first. Then repeat each listed deletion with the same range and limits, and set or clear
   the consent deadlines. For `types with one prefix` the audit log does not keep the prefix, not even in the full record:
   ask the user named there, or else delete every type in that range. For a withdrawn device,
   forget the events of its presence sensor up to the time listed.
6. Check the audit chain in the dashboard, then start core. The edges deliver what they kept, each event once.
7. When every backlog is zero, count the deleted ranges again. An event that had waited at an edge can fall into one.
8. Take a new snapshot. Dispose of the damaged original and superseded copies under your policy.

### Rehearse it

```sh
python scripts/recovery_drills.py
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
and are the same for everyone who may see them. While a signed-in dashboard is open on any view, a rule that matches shows
one banner, at most once per cooldown. Quiet hours hold the banners back, not the matches.

**Alert history** lists what the rules match in the stored data, also from when no dashboard was open. An entry goes when its
events are deleted or expire. System problems that are over are listed only for as long as healthy reports are kept (the
standard retention): without them a short fault cannot be told from a long one, and the page says from when on it can tell.
Ignored issues and planned maintenance raise no banner. An event that arrives more than 24
hours late is in the history only. A reload shows the banners of the current cooldown again.

No notification leaves the dashboard: with no page open, nobody is told. Check the time of the last check if the banner area
says that alerts could not be checked. A rule about a zone that no sensor reports any more says so and cannot match until it is
edited.

## Commission the inputs (experimental)

Use the project environment on the Pi. Stop the user service before opening a camera or radio it owns.
These commands require explicit local execution.

```sh
python scripts/pi_inputs.py gps --seconds 30
timeout 45 python scripts/pi_inputs.py camera --sensor cam --config /private/edge.toml --seconds 30
python scripts/sdr_rate_check.py --strict --msps 1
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
covering the server's local name, run `python scripts/pi_discovery.py publish --port 8883` on the server
in the foreground. This discloses the presence of the service and its port to that LAN. Stop it with
Ctrl-C. On the provisioning machine run `python scripts/pi_discovery.py check --broker broker.local`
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
python scripts/pi_delivery_check.py --node garden --host user@pi.local --container trial_core_1 --seconds 600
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
