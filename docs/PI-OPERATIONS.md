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
The first stage binds the broker and credentials. Keep the directory private. If interrupted, inspect the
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
