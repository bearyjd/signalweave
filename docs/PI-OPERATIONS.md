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

Stop **all** core, API and maintenance processes. Use a cleanly closed SQLite database on a trusted
local filesystem. The tool refuses journal, WAL and shared-memory sidecars. Never delete these to get
past the check. Reopen the database normally to recover pending writes, then shut down cleanly.
Use private directories, enough space for the full copy and the installed project interpreter.

```sh
python scripts/core_snapshot.py backup /data/core.db /private/snapshots/core-01.db
python scripts/core_snapshot.py verify /private/snapshots/core-01.db
python scripts/core_snapshot.py restore /private/snapshots/core-01.db /private/recovery/core.db
```

These commands validate SQLite integrity, the weather rollup and the retained audit chain. Compare the
printed tail with a separately retained trusted value to detect truncation. This cannot authenticate a
snapshot from an untrusted source. A snapshot only contains the core. Handle login data, secrets,
configuration and pending edge spools separately. Restore into isolation with publishing disabled.
Reconcile all subsequent deletions, consent withdrawals, policy and retention changes, pending commands
and queued events before reconnecting anything. If this cannot be done, keep the restore offline.
Apply deletion and expiry rules to every copy, including temporary files left by an abrupt shutdown.
Use encrypted storage and dispose of superseded copies under the same policy as the original.

## Overview alerts

Open **Needs attention → Overview alerts** after signing in. Choose problems only or include warnings,
set quiet hours in browser local time and select the interval for repeat announcements. Matching active
issues appear together by node while Overview refreshes. The banner uses the same issue list and respects
ignored items and maintenance. It hides on a refresh failure. Check the timestamp before acting.
The rules are private to this tab and reset at sign-out or reload. No browser notification permission,
background delivery or external service is involved.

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
