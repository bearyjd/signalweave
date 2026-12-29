# Deployment

**Setting SignalWeave up for the first time? Follow [Install SignalWeave](INSTALL.md).** This page is the reference.

See [Pi operations](PI-OPERATIONS.md) for the experimental user service and version rollback.

## Profiles

| File / profile | Contents | Verified |
|---|---|---|
| `docker-compose.yml` `sim` | plaintext broker, core, simulated edge (development only) | rootless podman, amd64 |
| `compose.secure.yml` `full` | TLS broker, core, API + dashboard, edge | rootless podman, amd64 |
| `compose.secure.yml` `server` | broker, core, API (edges connect from elsewhere) | `compose_profiles_smoke.sh`: separate stacks on **one** host |
| `compose.secure.yml` `edge` | edge node only (the Pi) | same; buffers until the server is reachable. Not across a real LAN |
| `compose.secure.yml` `monitoring` | Prometheus scraping `/metrics` | same: scrapes over TLS |
| `compose.secure.yml` `lab` | isolated lab container | runs; loopback only |

Docker and the arm64 image build are tried only in CI, not on a real host.

## Quick start: `scripts/signalweave_init.py`

One command sets up a server (needs rootless podman, podman-compose and openssl, and git for an install from a bundle; the script installs none of them; the first run builds the image, which downloads the python base image and its pip packages, so it needs network access then):
```bash
python3 scripts/signalweave_init.py --check          # first, if you like: reads and probes, changes nothing
python3 scripts/signalweave_init.py --node porch     # secrets, certificates, settings, stack, first admin account
```
It runs the preflight, stops if a check fails (with one fix step), then: makes `secrets/` with `scripts/init_secrets.py` (the same
files and layout as the manual path), writes `signalweave.env` (compose settings, no secret, mode 0600: the LAN address, the ports and
`SW_HOSTNAME`), starts the `server` profile of `compose.secure.yml` (`--profile full` adds a local edge), makes the first admin account and
prints, **to your terminal only**: the dashboard URL, the CA certificate path (`secrets/ca.crt`: trust it in your browser, copy it to each
Pi) and the one-time admin password. `--node <id>` makes that node's account (repeatable; also on later runs); `--host <name or IP>` adds a
name to the certificates (repeatable; the LAN address is always included); `--bind <address>` sets the address to listen on (below); `--no-start` stops before the stack (run it again to finish).

- **Idempotent.** A second run changes no file (not even a time stamp) and shows no secret. It never replaces or rotates an existing
  secret, certificate, settings file or account. A half-finished run is completed: missing files are made, existing ones kept.
  Replacing is explicit: `--reissue-certs` (new broker and API certificates, same CA; the stack is restarted),
  `--reset-admin` (a new admin password), `--reset-second-step` ([Lost phone](#lost-phone)), and the old way for a node password (delete `<id>.password`, run again).
- **One at a time.** An init, and `server_upkeep.py` too, holds a lock on the settings file and the secrets directory from before it reads them until
  it ends; `init_secrets.py`, run by hand, holds the one on the secrets directory. A second run says that another one is working, changes nothing and ends with
  status 1. `--check` takes no lock. The locks are names that the Linux kernel keeps, not files: they are gone with the run, also if it is killed. They hold on
  one computer: do not run two of these from two computers on a shared directory, nor one inside a container and one outside. Any account on the computer can
  hold such a name. If nothing of yours runs and the message stays, `ss -xap | grep signalweave-` shows the process, with `sudo` also that of another user.
- **The settings file is plain `NAME=value` lines.** The `--env-file` of podman-compose may hold more: spaces around the `=`, `export`, quotes, `${...}`, a
  comment behind the value. Some editors put an invisible byte order mark before the first line: save the file as UTF-8 without BOM, or delete the whole line and type it again. The commands do not guess what such a line means if it has one of the `SW_` names, or a quote that is left open. They name the line:

  | Command | With such a line |
  |---|---|
  | `signalweave_init.py`, also with `--check` | stops, nothing is changed |
  | `server_upkeep.py upgrade`, `rollback` | stops before anything is changed. Once begun, also on the way back from an upgrade that failed, it goes by the settings it read at the start, whatever happens to the file. If the file cannot be written then, the version to go back to is started all the same, and the command ends with status 3 and says how to get the file back from the backup. Only a rollback by hand that can still leave the server as it was does that, with status 1, or with status 3 if what runs is not healthy |
  | `server_upkeep.py backup` | warns, makes the backup and ends with status 0. It stops if the line has `SW_SECRETS`, or `SW_SECRETS` is below a quote that is left open. It goes on with a path such as `/x/my #1` that an earlier init wrote, if the secrets are there and not where compose reads it |
  | `server_upkeep.py restore` | leaves out the lines whose setting it writes itself, keeps the others at the end of the new file, does not use them, and says so |
  | `pi_deploy.py` | stops only if it needs that setting (the address, port or secrets; not if you give them). Spaces are fine. `add` runs init, which stops |

  Correct the line to `NAME=value`. Quotes around the path in `SW_COMMAND_KEY` are fine, comments on a line of their own too. Of a name that is there twice the last
  counts, as with compose. A secrets directory whose own name has a space before a `#`, or `${`, cannot be written so: stop the server, rename the
  directory, write the new path behind `SW_SECRETS=` (and `SW_COMMAND_KEY=`), and run init with the new path as `--secrets`.
- **The first admin password** is 24 characters from the operating system's random source. It is handed to the API's account tool on its
  standard input (never a command line, so not in `ps`), stored only as the salted scrypt hash the API always uses, and printed once. If
  standard output is not a terminal (a pipe, a file, a log), no account is made and nothing is printed; run it again in a terminal. It
  is not in any container log or file. **Lost it?** `python3 scripts/signalweave_init.py --reset-admin` makes a new one and ends the
  admin's sessions. It keeps the admin's second step, and says so. Login limits and password rules are untouched. If the stack cannot be asked whether an admin exists, none is made.
- **File permissions.** `secrets/` is mode 0700, `ca.key` and `clients.json` 0600. The other files in it (certificates, keys the
  broker and API read, node passwords) are world-readable *inside* that directory because rootless containers run as other user ids
  (see `init_secrets.py`); the directory is what keeps other host users out. Keep `ca.key` offline once certificates are issued.
- **Add a node later:** `python3 scripts/signalweave_init.py --node porch` (nothing else changes), then
  install the Pi with `python3 scripts/pi_deploy.py` ([Install SignalWeave](INSTALL.md)). A Pi without internet gets its packages from a
  bundle ([how](INSTALL.md#8-without-internet), experimental, ADR-0039). A server's install, updates and restore can come from a bundle too ([how](INSTALL.md#the-server-from-a-bundle), experimental, ADR-0040).
- **The address.** Ports 8443 (dashboard) and 8883 (broker; change with `--api-port`, `--mqtt-port`) bind one address: the one towards the
  default route, or the one given with `--bind`, an IPv4 address that this machine has now (`0.0.0.0` is refused: it would listen on every
  network). One that is not private needs `--allow-public-bind` too. Without a default route and `--bind` it is the first `--host` that is an
  address of this machine. If there is none, init stops before it makes or changes anything of the server (only a
  profile that you ask for with `--save-profile` is written first, as with every check that fails); earlier versions bound 127.0.0.1 then, and no node could
  connect. `--bind 127.0.0.1` is for a trial on this computer alone.
- **An existing settings file keeps its address**, also if `--bind` names another: the check and init say so. If an address in
  it is not private, init stops until you add `--allow-public-bind`, also if the file was edited by hand. If the certificates do not carry that address, the message names the whole command: `--bind`, `--reissue-certs` and the flag. `--bind <address> --reissue-certs` moves the
  server. A reissue without `--bind` keeps an address that was chosen with it (the line `SW_BIND_CHOSEN` in the settings file) while this
  machine has it; else it takes the one towards the default route; without a route the one in the file if this machine has it, then `--host`.
  A setup profile does not hold the address. Closed networks: [INSTALL.md](INSTALL.md#addresses-without-a-router).
- The compose project is
  `signalweave` (`--project`). It never starts the code of a newer source tree: for that see "Upgrade and roll back". Restart later with `podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile server up -d --no-build`.
- Verified: the real command against rootless podman (amd64) (first run, second run byte-identical, `--reset-admin`,
  login with the printed password), `tests/test_server_init.py` (faked probes), and `tests/compose_secure_smoke.sh` after the change.
  Without a route: only the script, in a network namespace that has nothing but loopback (`bwrap`). Not run: Docker, arm64, a real network without a
  router, a Pi on one.

- **Site time zone**: `--timezone Europe/Berlin` (default UTC). It decides where a day starts on the dashboard, and the times it
  shows. An unknown name is refused before anything is written. On an existing install the option changes only this line of the settings
  file, and the restart that follows recreates the containers that use it (not run here on a real stack). A setup profile keeps it.

### Event history, times and exports
- **History** lists the events of one day, oldest or newest first, filtered by event, zone, node, sensor and real or simulated; a click on
  a bar of *Vehicle arrivals per day* opens that day. Days are site days: 23 or 25 hours when the clocks change, and the page says so.
  "Times in" at the top switches everything, days included, to UTC.
- Paging lists each event once, also while events keep arriving: those that arrive late are listed at the end under their own heading. A
  list left open across a restart of the server, or for which events were deleted meanwhile, should be refreshed.
- **Export** (admin) as JSON lines or CSV, from History (the selection) or Admin (a range of days). It is streamed, so its size is not
  limited by the server's memory; the browser holds the file until it is complete, so an export that breaks leaves no half file. An export during which
  events it had yet to read were deleted breaks off too: export again. For very
  large ranges use the API directly: `GET /api/export?since=...&until=...&format=csv`. A CSV cell that a spreadsheet could run as a formula
  starts with an apostrophe.
- **Handover bundle** (experimental, admin): one zip of a period to give to somebody else, with the events (JSON lines and CSV), when nobody was
  watching, the audit records of the period, a README in plain words, an empty incident log and `MANIFEST.sha256`. From Admin (the same days as
  an export, "Handover bundle"), or on the server's computer, which can also add your own files, byte for byte and never parsed. The server
  runs in a container (`podman ps` shows its name), so copy the file in, build, copy the bundle out and delete it there:
  ```sh
  podman cp note.txt signalweave_api_1:/data/
  podman exec signalweave_api_1 python -m signalweave_api.handover --since 2026-03-01 --until 2026-03-07 --attach /data/note.txt --out /data/bundle.zip
  podman cp signalweave_api_1:/data/bundle.zip .
  podman exec signalweave_api_1 rm /data/bundle.zip /data/note.txt
  ```
  Here `--until` is the last day and is included; in the dashboard "Until" is not.
  The audit records in it are those about the data and the sensors, without sign-ins, account names or addresses. It can show where a node
  was, if one sends its position, and when somebody was at home. An attached file has to be readable by uid 10001 in the container. No deletion or retention reaches a bundle or a copy that you leave in
  `/data`. A bundle is refused while the disk is nearly full (under 256 MB free, plus room for attached files). The checksums show that a file was not changed after the bundle was made, not that it is true. One is built at a time.
- An export made from the dashboard begins with rows that say when nobody was watching, unless you untick the box beside the buttons. They are
  no events: their type begins with `coverage.` and their `data` column says `coverage`. Leave them out before you count rows. `coverage.summary` has
  the period, the filters and the seconds watched, not watched and not known; there is one `coverage.gap` for each gap and sensor, and one
  `coverage.change` when a camera was added or removed or its setup changed. The API adds them only with `coverage=rows`. The answer always has the
  header `X-SignalWeave-Coverage: partly; watched_s=...; length_s=...`.
- Every view shows when it was last loaded. If a load fails, it says why, marks what it still shows as out of date, and offers a retry.

### Saved setup profile (experimental)

A setup profile is one plain TOML file with the choices of a setup, so that a reinstall or a second server or node repeats them
without asking again. Write it with `--save-profile FILE`, read it with `--profile FILE` (the old words `--profile server|full`
still mean the compose profile, now also `--stack`; to read a file called `server` write `./server`). What you type wins over the
file; lists (`hosts`, `nodes`) are joined.
```bash
python3 scripts/signalweave_init.py --save-profile setup.toml --host sw.lan --node porch --api-port 9443   # keep the choices
python3 scripts/signalweave_init.py --check --profile setup.toml    # the preflight runs against the profile's ports and names
python3 scripts/signalweave_init.py --profile setup.toml            # on the new server
python3 -m signalweave_edge.firstrun save-profile setup.toml        # on a node: its id and which sensors are real
python3 -m signalweave_edge.firstrun init --profile setup.toml      # on the next node (--node-id wins over the file)
```
```toml
version = 1
[server]                  # ports 1..65535; stack "server" or "full"; hosts are LAN names or IPs; nodes get accounts
api_port = 8443
mqtt_port = 8883
stack = "server"
hosts = ["sw.lan"]
nodes = ["porch"]
timezone = "Europe/Berlin"  # optional
[retention]               # days per category (ephemeral, short, standard, long, audit); 1..3650, audit at least 30
standard = 90
[edge]
node_id = "porch"
[sensors]                 # gps, sdr, cam, wx: "simulated", "real" or "none" ("real" = the preset of `use`; no real weather)
gps = "real"
sdr = "simulated"
```
- **No secret, ever.** The keys are a closed list; an unknown section or key, a wrong type or a value outside its range is refused with a
  fixed sentence that repeats nothing from the file, and a file with a higher `version` says it was made by a newer version. There is
  no key for a password, key, token, certificate or address of a device, and none can be added in the file. Reading a profile never
  changes a secret, certificate or account (`tests/test_setup_profile.py` greps a profile after a full init and compares the
  secrets directory before and after an import). Zones, their names and presets are not stored: they live in the edge config.
- **Retention** is applied to a running stack (the same setting the dashboard's admin changes, recorded in the audit log as `init`);
  setting the same days again changes nothing. With `--no-start` it is not applied, and says so. `--retention CATEGORY=DAYS` does the same from
  the command line. It is only kept in a profile if you gave it (init cannot read it back from the stack).
- `--save-profile` writes atomically, leaves an identical file alone, and refuses to replace a file that is not a setup profile. It
  cannot be combined with `--check` (which changes nothing).
- The edge side keeps the node id and, for the first-run sensors (`gps`, `sdr`, `cam`, `wx`), whether each is simulated, real or absent;
  real sensors are only tried when the node starts. A sensor of another kind is left out of the profile, not guessed.
- Verified by tests with faked probes (round trip, no secret, idempotency, bad and newer files, preflight against the profile).
  Not run: a second real server or Pi from one profile.

### Preflight (`--check`)
Read-only: it reads files and asks tools questions (`podman info`, `timedatectl`, `openssl x509`), binds and releases local ports, and asks
the kernel which local address routes outward without sending a packet. It makes no network call and creates no file or directory.
Where the host cannot be probed it says **NOT CHECKED** with the reason; that is never a pass. Exit status 1 only if a check fails.

| id | Checks | Statuses |
|---|---|---|
| `runtime` | a container engine and a compose tool | pass, fail |
| `rootless` | the engine runs without root | pass, warn, not_checked |
| `openssl` | openssl present for certificates | pass, fail |
| `git` | git present, to know the version of the folder; an install from a bundle needs it | pass, warn, fail |
| `bundle` | with `--bundle DIR`: everything that would stop an install from it: damage, version, changed files of this folder, images, podman, processor, room, a server with data | pass, fail, not_checked |
| `ports` | dashboard and broker ports free (or held by this install's stack) | pass, warn, fail |
| `disk` | free space where the install lives (2 GiB, 500 MiB) | pass, warn, fail |
| `storage_path` | install and secrets directories writable | pass, fail |
| `clock` | system clock between 2025 and 2100 | pass, fail |
| `ntp` | clock synchronised, if the platform says | pass, warn, not_checked |
| `lan_address` | the LAN address and names the certificates will carry; an existing certificate that lacks them. Fails if init would not know where to listen (no default route, no `--bind`, no `--host` of this machine) or cannot use `--bind`; warns if the server listens on this computer alone, or if the settings file has another address than `--bind` or one this machine does not have, or if init will ask for `--allow-public-bind` (`data.needs_allow_public_bind`). `data.no_default_route` is there, and true, only without a default route | pass, warn, fail |
| `existing_install` | secrets state: none, partial or complete (what init keeps, what it completes) | pass, warn |
| `server_image` | the server image on this machine is built from this source folder. An existing image is kept: `--rebuild` builds it anew for a first install, `server_upkeep.py upgrade` for a server in use | pass, warn, not_checked |
| `camera_device` | with `--camera /dev/videoN`: the device exists and is readable | pass, fail, not_checked |
| `camera_fps` | 10 second frame count (needs OpenCV): a quick check, **not a benchmark**; it proves nothing about the camera | pass, warn, fail, not_checked |
| `node_conflict` | with `--node <id>`: the id is already an account on this server (and, with `--core-db <path>`, in that database, opened read-only) | pass, warn, fail, not_checked |

`camera_fps` thresholds (5 and 1 frames per second) are our own choice for "a quick look", not a requirement of any adapter. The node check
only reports; it changes nothing about connecting (ADR-0016). Run it on the server (it needs this install's `secrets/clients.json`); on a
Pi it says not checked. `--json` (with `--check`) prints one document: `{"schema": 1, "ok": bool, "counts": {pass, warn, fail, not_checked},
"checks": [{"id", "status", "text", "fix", "data"}]}`. `id` and `status` come from the closed sets above; `text` and `fix` are fixed
wording from the script; `data` holds numbers, booleans and the validated LAN address only. No host name, device name or path is in it
(the human output may show local paths in brackets). If a setup profile, a retention or a time zone cannot be used, no check is made:
`ok` is false, `checks` is empty, and `error` holds a fixed sentence with the reason (the key is there only then). A command line that is
itself wrong (an unknown option, a port out of range) ends with status 2 and a message on standard error, without a document.

## Manual setup (reference)
What `signalweave_init.py` does, step by step. Use it to understand or repair an install.
**Not for a server that was installed from a bundle** (`SW_PULL=never` in `signalweave.env`): the commands here build or download what is
missing. Start such a server with `python3 scripts/signalweave_init.py`; after `--bundle ... --no-start` too.

### Single host

```bash
python3 scripts/init_secrets.py secrets --node node-a
podman-compose -f compose.secure.yml --profile full up -d --build
podman exec -it signalweave_api_1 python -m signalweave_api.users add admin --role admin   # name may differ: `podman ps`
```
Open `https://localhost:8443` and trust `secrets/ca.crt`. Ports bind 127.0.0.1 unless
`SW_API_BIND` / `SW_MQTT_BIND` say otherwise.

### Server plus Pi
1. Server: `init_secrets.py secrets --node porch --host server.lan`, then `SW_MQTT_BIND=<LAN IP>
   SW_API_BIND=<LAN IP> SW_HOSTNAME=server.lan ... --profile server up -d`.
2. Pi, in a container (as a service, use [the guide](INSTALL.md) instead): copy `secrets/ca.crt` and `secrets/porch.password` (only these) into `./secrets/`, then
   `SW_NODE_ID=porch SW_MQTT_HOST=server.lan ... --profile edge up -d`. To let the dashboard change this node's
   settings, also copy `secrets/commands/porch.key` to `./secrets/porch.command.key` and add `SW_COMMAND_KEY=./secrets/porch.command.key`
   (see "Settings pushed from the dashboard").

Add a node later with `init_secrets.py secrets --node <id>`. Revoke one with `--revoke <id>`. Rotate a
password by deleting `<id>.password` and running the script again (then copy the new file to that
node). Restart the broker after any of these. Certificates last 825 days; there is no automatic
rotation.

**One connection per account.** The broker sets each client's id to its username
(`use_username_as_clientid`), so another node's credentials cannot take over a node's session by choosing
its client id (T20). The price: two clients using the same account disconnect each other. Give every node,
Home Assistant and any tool of yours its own account, and do not run a second copy of a node with the same
id. On upgrade, core's MQTT session id changes from `sw-core` to `core`; the old persistent session stays on
the broker until it expires (7 days) and the edges re-send anything unacknowledged, so nothing is lost.

**An account for a tool of your own.** Add a line to `secrets/passwd` (made with `mosquitto_passwd`) and its rules to
`secrets/acl` (`user <name>`, then `topic read ...`), and restart the broker. Choose a name that no node has. `init_secrets.py`,
`signalweave_init.py` and an upgrade add to these two files only what is missing, and keep every other line. That includes the
rules this version needs: one that you took out comes back. `--revoke <id>` takes out the account of that node and all rules below
its name. The broker's configuration (`infrastructure/docker/mosquitto.secure.conf`) belongs to the source tree: no command writes to
it, but it is not in a backup either, so keep a change of your own in git.

**Two edges with one node id** (a copied configuration, or a stolen password). Both ends say so; neither is blocked:
- The dashboard's Nodes table reads "two edges are using this node id" and the audit log records `node.conflict`
  (at most hourly). It needs each edge's report to get through a few times, about 15 minutes, and clears 30
  minutes at most after the second one stops.
- On the TLS broker each edge's log says "another client is using this node's account" after three disconnects
  in five minutes, and `session_takeovers` in its report counts them. A stolen password used by something that
  is not an edge shows up only this way.
- Fix it by stopping one edge, or giving it its own id (`init_secrets.py secrets --node <id>`). If the password
  may be stolen, rotate it.

Each install keeps a random number in `/data/spool.db.instance` (`SW_INSTANCE_FILE`) to tell them apart. If you
clone a node's disk, delete that file on the copy. If the edge log says it cannot keep the number, fix the
permissions: until then its event ids are made without it. Deleting it, or the `edge-data` volume, just makes a new
number. The node's count of lost events belongs to the number and starts again with it. Upgrading changes the simulated sensors' event ids once, so a simulated node restarted right after the
upgrade stores the current simulated day a second time.

## First run on simulated sensors
A new edge node can start with every sensor simulated, so the dashboard shows data within minutes, and then move to
real sensors one at a time. Nothing here needs hardware, and the long soak test is optional.
```bash
python -m signalweave_edge.firstrun init --config ~/sw-edge/edge.toml --node-id node-pi   # all sensors simulated
python -m signalweave_edge.firstrun status --config ~/sw-edge/edge.toml                  # what is simulated, what is real
```
(On a Pi that was set up with [the guide](INSTALL.md) this is done already, and `python3 scripts/pi_deploy.py sensor …` on the
server replaces the commands of this section. By hand, run them with the node's `PYTHONPATH`, the `packages`, `apps/edge`,
`adapters/*` and `simulations` directories. `init` refuses to overwrite a file without
`--force`, and keeps the old one as `edge.toml.bak`.) The file it writes has the four simulated sensors of the shipped
`infrastructure/docker/edge.toml`, with `visits_per_day = 1000` on the simulated camera so that an arrival shows a few
minutes after midnight UTC rather than about 06:00. Start the node as usual; a fresh server needs nothing else.

What you see: every simulated event carries `provenance.synthetic = true`. The dashboard shows a **SIMULATED** badge
beside simulated sensors, events, adapters, nodes, radio and chart data, and a banner that cannot be dismissed,
"Showing simulated data: enable your real sensors", with the next step, for as long as a sensor that reported in
the last 15 minutes is simulated. With no data at all the banner says so and names `init`. Silent sensors are not
counted, so the banner goes away once the simulated ones are switched or stopped. The commands are shown to admins; the
other roles read that an admin can do it.

Admins also get a checklist on the Overview, "Finish setting up" (`GET /api/setup`, admin only, read-only): a node has
connected, a real sensor has reported, zones are drawn and a walk test was run for every real camera, retention was
chosen, no simulated data is left. Each step is worked out from stored data on every request, and the next open one comes
with its exact command (`scripts/pi_deploy.py`, for a node set up with [the guide](INSTALL.md)) or the place in the dashboard. It grants nothing and pairs
nothing. "Has reported" means that core holds a reading or a working report of a real sensor from any time, so a later
fault or switching the sensor off does not reopen the step. "Chosen" means that an admin saved a level or days once; applying the level that is already set counts. That
a real camera was walked through is remembered as the time of its last test (the test's result is still dropped after a day).
The last step names the days and the box "Delete simulated events only" (Admin, Export or delete), which keeps the real events of
those days: on the day of the set-up they include what the real sensors said about themselves, on which the other steps rest.

### Switching a sensor to a real one
One command changes one sensor in `edge.toml` and keeps its id, so nothing else is edited and the dashboard keeps one row:
```bash
export SW_EDGE_CONFIG=~/sw-edge/edge.toml   # the file `init` wrote; or add --config ~/sw-edge/edge.toml to each command
python -m signalweave_edge.firstrun use gps gpsd                      # settings of a gpsd on this host
python -m signalweave_edge.firstrun use sdr sdr                       # SoapySDR, bladeRF, one band (experimental)
python -m signalweave_edge.firstrun use cam camera --set source=/dev/video0 --set detector=yolox \
    --set model=/models/yolox_nano.onnx                                # --set takes JSON or text
python -m signalweave_edge.firstrun use gps sim-gps                   # and back
python -m signalweave_edge.firstrun remove wx                         # drop a sensor with no real type
```
then restart the node. The command reads the result back the way the node does before it replaces the file
(`edge.toml.bak` keeps the previous one), and never opens a device or a connection: whether the radio, camera or
gpsd works shows when the node starts, in its log and in Admin, Sensors and their adapters. `camera` starts with `detector = "motion"`
(no model file, motion events only: use `yolox` for vehicles). **The motion preset produces no arrival statistics**:
it emits `motion.detected` only, never `vision.vehicle.*`, so Overview's arrivals stay at 0 and the learning-progress
card says "needs a vehicle detector" instead of a date. The one fix is `use cam camera --set detector=yolox --set model=<file>`
and a restart. `presence` and plugins need settings of their own:
write those blocks by hand. **There is no real weather adapter**: the simulated weather sensor `wx` cannot be
switched, so the banner says "mixed" until you `remove wx` and the sensor has been silent for 15 minutes. After that the
rain comparison has no weather source (its card keeps asking for wet and dry days that can only come from the simulated sensor). Nothing here is measured on hardware: a switched sensor is `hardware-dependent` or
`experimental` as docs/HARDWARE.md says, never `proven`.

### Mixing simulated and real data
The Activity charts never add the two together by accident. While both exist, the page starts on real data (also when a
real sensor starts reporting while the page is open, unless the viewer has already chosen) and offers
"Real only", "Simulated only" or "Real and simulated together" (and Overview's figures are the real data's, marked
"(real only)"). `/api/summary` and `/api/progress` take `source=all|real|simulated` (default `all`); the summary also
says how many real and simulated vehicle events it covers (`provenance`: its window or the last 7 days, whichever is longer, because `vehicles_present` looks back a week; `mixed` is judged over that span). `/api/first-run` gives the state
(`empty`, `simulated`, `mixed`, `real`) and a next-step code, `/api/sensors` a `synthetic` flag per sensor (the newest
event decides, so a sensor switched to real counts as real at once), and `/api/rf` the counts for the radio page. `/api/rf` also takes `source=all|real|simulated`; the Radio page starts on
real measurements when both kinds exist and offers the same three choices.

### Typical hours, the 24-hour digest and outages (experimental)
Activity has a "Typical arrivals by hour of week" grid (7 rows by 24 cells, from `baseline_hour_of_week` in `/api/summary`,
for the chosen source): every cell shows its median arrivals as a number, `?` while fewer than 3 earlier same-weekday days are
behind it ("still learning, 1 of 3 days" in its `aria-label`), `*` when days were left out of it for an outage. The grid is
one tab stop; arrow keys, Home and End move between cells. "Last 24 hours" is `GET /api/digest?hours=24&source=&tz=`
(any signed-in role): the last 24 complete local hours (24 real hours, so 23 or 25 local labels on a clock-change day),
arrivals, typical stay, the unusual hours with an expected range, the hours not judged, and the sensors with gaps, in fixed
sentences. It is computed on each request and stored nowhere; **it is not sent** (no email, push, webhook or MQTT). Saved
alerts can be sent to an address, or mailed through a mail server, on the site's own network, if an admin sets that up: [guide](ALERTS.md).
A visit that moves between zones is one arrival and one visit, timed from its first entry to its last exit. The heatmap
counts it in the hour of its first entry of the day. The digest's hours count it in each hour in which it entered a zone,
so they can add up to more than its arrivals.
A motion-only camera (its own `sensor.adapter` description says `vehicle_events` false) counts no arrivals, so a zero from it is
not data. For a source whose cameras are all like that, `/api/digest` returns `needs_detector: true`, `arrivals` and
`dwell_median_s` null, every hour `not_measured` and one sentence that says "not measured" with the command to switch
the detector; `/api/summary` returns `needs_detector: true`, `baseline_hour_of_week.measured: false` with no value in any cell
(the grid shows `n/a`, "not measured" in the `aria-label`) and no unusual days. A node that does not say what it emits is not judged.
**Was anybody watching?** One function answers that for the summary, the digest, the unusual hours, the learning progress and the
drift check (`signalweave_core/coverage.py`, ADR-0029, experimental). Time is *watched* between two healthy reports of a camera at most 15 minutes
apart, *not watched* when it reported a fault, was switched off, restarted or was silent, and *not known* when nothing more was heard,
or when the data expired, was deleted or was refused, or the node's clock was wrong. A total is watched only while all expected cameras were.
- An hour of which any part was not watched is *incomplete*: it is never called unusual, and is left out of the typical value of its cell on
  that day only. A day is left out if more than 15 minutes of it are missing. Today is always left out.
- `/api/summary`, `/api/digest`, `/api/history` (first page), `/api/alerts/history` (if a rule about activity is on) and `/api/rf` carry it as
  `coverage`: the state, seconds watched, not watched and not known, the gaps with their reasons, and
  when a camera's zones or software changed; the summary also by day, week, zone and hour of the week.
- A camera is expected from its first report until an admin says it was removed (`POST /api/cameras/remove` with `node`, `sensor` and optionally
  `at`), or its node is forgotten. **Until then a dead or renamed camera makes every total incomplete.** A camera is recognised by what it says of
  itself or by its events, and otherwise by an id that ends in `-cam`.
- In the history the filters decide which sensors had to be watched: a type, node, sensor or zone, else all that report their health. A list of
  everything is known only for as long as all in it is kept: where a radio sends spectra that is 7 days, so filter by type to look further back.
- `/api/alerts` has `cameras_now` (`watched`, `not_watched` or `unknown`) if a rule that is on waits for something a camera sees. It is read at most
  every 30 seconds. The rain comparison says how many days it compared and left out (`days_compared`, `days_left_out`; today is in neither).
- When core starts for the first time after the upgrade it builds an index over the health reports, which stops writing for that time (7 s for
  a synthetic year on a workstation; not measured on a Pi). The record of zone changes begins with the upgrade.
- Give each node a right clock (NTP). Time stamped by a wrong clock counts as not known.

An unusual hour is judged like a day: median and MAD of the same hour of the week on earlier days (floor 1), threshold 3.5. Hourly counts are
small, so with a typical value of 5 or less no quiet hour is ever called unusual (the expected range then starts at 0); this is deliberate, not
tuned on real data. The hour that does not exist on a spring-forward day is skipped in the history; on a fall-back day only the first pass of the
repeated hour enters it. A half-hour offset change inside an hour (Lord Howe) is not handled. Not checked on real data.

### Learning progress
Activity has a "Learning progress" card, from `/api/progress` (any signed-in role): for the unusual-days baseline
("1 of 3 same weekdays collected (Monday); first result expected on 2026-03-23 if no more data is missed"), the
hour-of-week baseline (weekdays that have their 3 days, hours ready of 168) and the rain comparison (wet and dry days,
3 of each). It counts days as the detectors do: a day with a camera gap, or one that is not over, does not count; a quiet
day with a healthy camera does. Dates are local calendar dates in the dashboard's time zone, so a 23- or 25-hour
day moves nothing; a Sunday hour that does not exist on the spring-forward day needs one more day for that one cell
and the card says so. When the cameras of the chosen source say (in their `sensor.adapter` event: `vision_events`, `vehicle_events`)
that they cannot emit vehicle events, as with `detector = "motion"`, every line reads "needs a vehicle detector" with the
`firstrun use` step and no date, because zero-arrival days from such a camera are not data (a node that does not say is not
judged). The dates assume no further gaps, and the rain comparison names none because it depends on the weather.

## Pi end-to-end check (experimental)
To install a Pi, follow [Install SignalWeave](INSTALL.md). This section is about a test that sets a server and an edge up,
checks them and takes them away again.

**Status: experimental.** `scripts/pi_quickstart.py` ran once against a Pi 5 and passed its six checks
(2026-12-14, research/HARDWARE-BENCHMARKS.md). In that run
`python3-soapysdr` was not installed: its files were unpacked into the home directory
(`apt-get download python3-soapysdr && dpkg -x`) and passed with `--pi-pythonpath`; the `~/sw-venv` already existed. A server on
a Linux workstation, one edge node on a Raspberry Pi 5 with a bladeRF 2.0 micro (receive only, one 2 MSPS band at
915 MHz) and simulated GPS, camera and weather sensors. No camera device is opened unless you ask: `--camera /dev/video0
--camera-model <model on the Pi>` adds the real webcam as `node-pi-webcam` beside the simulated camera (which stays,
so that the dashboard check has arrivals), with no preview. Check 3 then also needs the webcam to report without a
fault. The Pi's Python needs OpenCV and onnxruntime for this: `--pi-pythonpath` takes several directories separated by
colons. The option has unit tests and a dry run only; no full run has used it.

It sets everything up, checks the result, and removes the server stack, keys and edge again:
```bash
python3 scripts/pi_quickstart.py --host <user>@<pi> --dry-run   # prints every command, runs none
python3 scripts/pi_quickstart.py --host <user>@<pi>             # about 45 min; evidence in research/overnight/
```
It uses ports 28301 and 28311, the compose project `sw-int-srv` and an image of its own
(`localhost/signalweave:sw-int`, which stays afterwards). Files it overwrites under `~/signalweave` on the Pi are kept
in `~/signalweave.before-<stamp>`.

## Settings pushed from the dashboard
An admin can switch adapters on and off and redraw camera zones from the dashboard (ADR-0010). Each change is
a command signed with a per-node key (`secrets/commands/<node>.key`, made by `scripts/init_secrets.py`),
sent through the broker, applied by the node and confirmed back; it shows under Admin, "Settings sent to
nodes". A command that is not answered expires: after an hour, or, if others for the same node were waiting when it was sent, an hour after the last of those.
So with several waiting it can take some hours.
- **The editor needs to know what the camera has**, because what it sends replaces all of it. It does not open while the camera has been silent for over two hours, while its last
  report is not certain, or while another admin's change of the same camera has no answer. An empty map of a silent camera does not mean that it has no zones.
- **Switching a sensor off does not wait** for earlier changes. An earlier change of the same sensor that has no answer yet is marked
  "Replaced" and not carried out any more; what it said about other sensors follows as a new row with the time of the old one, and is good for no longer. Send it again if you still want it.
- **"Refused by the node" (failed) for a sensor that you switched off:** it is off, but the node could not save that (its disk is probably full)
  and may start it again after a restart. The node tries again every five minutes. Make space on it; you need not send the change again.
- **A change is "too large"** when it holds more zones than a node reads at once (16 KB): send them one camera at a time.
- **Result per node, and revert (ADR-0020):** Admin shows each node's newest change as Applied, Refused by the
  node (with its reason), No answer yet, Timed out, or Replaced. An admin can press Revert on a change the node applied: that
  sends a new command with the value the node reported before (never a repeat of the old command), and shows its own
  result. A change cannot be reverted if it was not applied, was already reverted, a newer change touches the same
  sensors, or the earlier value was not known (a sensor the node never reported, or a camera with no zones).
- **Upgrading a deployment from before the command keys:** `scripts/server_upkeep.py upgrade` does this step. By hand: run `scripts/init_secrets.py secrets` again on the server (it only adds
  the new keys and ACL lines; a node password whose file you deleted here is made anew, which the upgrade command does not do), then restart the broker and recreate core and the API. Core now mounts
  `secrets/commands`, so it will not start until that directory exists.
- **Turn it on for a node:** on a Pi set up with [the guide](INSTALL.md), install again with `--remote-settings`. In a container: copy `secrets/commands/<node>.key` to that node and start it with
  `SW_COMMAND_KEY=<path to that file>`. Without it the node takes no settings from the server, which is the
  default. A single-host stack: `SW_COMMAND_KEY=./secrets/commands/node-a.key`.
- **Turn it off for a node:** start it without `SW_COMMAND_KEY`. It then ignores every command. To cut a node
  off for good, revoke it with `--revoke`.
- **Reset a key:** delete `secrets/commands/<node>.key`, run `init_secrets.py`, restart core and copy the new
  key to the node.
- The node keeps what it was told in `/data/remote.json` (its `edge-data` volume) and applies it again after a
  restart. Delete that file on the node to go back to what `edge.toml` says.
- **"It is not certain which zones ... has now":** what is sent replaces all zones of the camera, so the server refuses it
  while the camera's reports disagree, for example when an older one arrived late or the newest was deleted. Wait for the
  next report (at most an hour) or restart the edge, then open the editor again. If the node's clock is or was wrong,
  correct it; then it takes two hours.
- **Choose what a sensor is (experimental, ADR-0031):** if the node was installed with `--offer`, or an `[[option]]` block was
  written for a sensor, Admin has a card "What a sensor is". A choice is only a name; a real sensor needs your password again, and a code if you have a second step.
  In a container, write the blocks to the mounted `edge.toml` with `python -m signalweave_edge.firstrun offer`. Whatever is
  changed for that sensor on the node ends the choice. "An earlier change of this sensor waits for the node's answer": try again when
  that has a result; a node gets its changes one at a time and in order. After a long outage the answer comes only when the node has sent
  the events it stored, which can take minutes. Switching off does not wait for that.
- **Change the version of a node (experimental, ADR-0037, [tried on one Raspberry Pi](../research/HARDWARE-BENCHMARKS.md), without a power cut):** Admin, "Versions" shows what runs on each node that was installed with
  `--remote-updates`. A version that was brought there with `--stage-only` can be started, and the one before again; both need your password, and a code if you have a second step.
  The node goes back by itself if the server gets no event from the new one within five minutes. "Sent" and "applied" mean that it began: the
  card says how it ended. The history of settings has no Revert for it: the way back is in that card too. Not for nodes in a container: their version is the image. How to: [INSTALL.md](INSTALL.md#update-from-the-dashboard).
- **Sign out everywhere**, at the top of each page, ends every session of your account on all devices. An export that is running breaks off. API tokens go on working: revoke them in Admin.
- Not changeable from the dashboard: adding adapters, sources and device paths, camera privacy masks,
  `masked_zones`, the profile, retention and credentials. Edit `edge.toml` on the node for those.

## Detection overlay and suggested zones (experimental)

Both need the camera preview (`preview_path` on the camera and the same path as `SW_PREVIEW_PATH` for the API, one
camera) and are in "Edit zones and lines" of the "Zones and lines" card, admins only. Nothing here says how well the camera
detects; every part is labelled "experimental, a suggestion, check it", and the limits below are not measured.

- **Detections on the frame.** After ticking "Draw over the camera preview", a second option (off by default) draws the
  boxes of the latest detections and their class name (person, vehicle, animal, package, motion) over the masked frame,
  from numbers the API sends (`GET /api/preview/detections`); no extra picture, no face, no id. Boxes touching a privacy
  mask are not sent. It is refreshed with the preview (about every 10 s), so it lags the real scene.
- **Suggested zones.** "Suggest zones" asks the server for up to 3 rectangles where tracks tended to start, stop or stand
  still (`GET /api/zones/suggestions`), drawn dashed. "Accept into the editor" adds one as a zone named "Suggested 1"
  and so on; you can then Remove it, add others and Send as usual, nothing is sent before. "Discard" drops it. A
  suggestion is a rough guess from coarse counts, not a recommendation: check each one against the frame. The counts
  cover only what this camera adapter has seen since it started, at most 72 hours, in its memory (a restart empties
  them), so a new camera suggests nothing yet. Rectangles on an existing zone are left out.
- Needs a fresh frame: after about 60 s without one, both answer "not available". Not measured: any real camera, a
  moving camera, a busy or very quiet scene, or how often a suggestion is useful. See ADR-0021 and docs/PRIVACY.md.

## Zone presets and the walk test (experimental)

Both are in the dashboard's "Zones and lines" card (operators see them, admins change things). They are setup aids,
not a measurement of the camera: nothing here says how well it detects, only whether it produced events in each zone
during one walk.

- **Presets.** In "Edit zones and lines", the preset list (Driveway, Porch, Yard, Street edge, Gate; a closed list in
  `signalweave_events/zone_presets.py`, served by `GET /api/zones/presets`) places a ready shape as the corners being
  drawn and fills the name. The shapes are design judgement for a typical front view: undo or clear corners and click
  the real ones before adding the zone. A preset is sent like any zone (ADR-0010) and the node checks it again. Names
  you type yourself keep the zone-name rule.
- **Walk test.** An admin picks a camera and presses "Start walk test"; for 5 minutes each zone shows "Not seen yet"
  until a vision event of that camera (any `vision.*` type, simulated or real) arrives with that zone, then "Seen"
  with a count (at most 999). "Stop walk test" ends it early; a finished result stays 24 hours. When every zone
  stayed empty the wording is the needs-attention one for a quiet sensor (`no_data` in `signalweave_core/attention.py`);
  when only some did, a fixed sentence says to check that the zone covers where you walked (no new cause, and the test
  raises no item on the panel). The result is the same fixed text for everyone: no image, face,
  track or identity is stored or returned, and a zone the camera masks is never reported, so it is never listed or
  counted. A zone that was not seen says so if the camera was not watching, or is not known to have been, for part of the
  walk. API: `GET /api/walktests` (operator), `POST /api/walktests` and `/stop` with `{node, sensor}` (admin;
  audit records `walktest.started` and `walktest.stopped`). The state is one row of `settings`.
- Time. Which events belong to a test is decided by arrival order at core and core's receipt clock, not a node's
  timestamp, except that an event stamped more than 2 minutes before the start is a replay (a spool flush after a
  reconnect) and is not counted; a node clock far behind therefore shows "not seen". The length of a test is core's own clock via
  `attention._age`: if core's clock steps back, or core is away for longer than the test, it reads as finished, never
  as running for longer. Start it again.
- Not claimed: no accuracy, range or false-alarm figure. Real cameras are untested here (synthetic events only);
  treat it as experimental until a real walk has been recorded in research/HARDWARE-BENCHMARKS.md.

- **Count check** (ADR-0030; how to do one: docs/OPERATOR-HANDBOOK.md). An admin taps for each one that enters a zone, or passes a line one way; core compares that with the
  camera's counts once the camera has reported from after the end. Operators read the results, viewers get nothing. API: `GET /api/countchecks`
  (operator); `POST /api/countchecks` with `{node, sensor, zone, kind}`, or for a line `{node, sensor, line, way, kind}` (`way`: `in` or `out`;
  such a check has `line` and `way` in place of `zone`), `POST /api/countchecks/{id}/taps` and `/stop` with
  `{elapsed_ms, taps: [{n, at_ms}], undo: [n]}`, `DELETE /api/countchecks/{id}` (admin; only who started it can tap). Audit records
  `countcheck.started`, `.stopped` and `.deleted`, without zone or counts. A camera that only detects motion is refused (409). The
  state is one row of `settings`. Core works the results out and deletes the single taps, so it must be running.

## Home Assistant
Start core with `SW_HOMEASSISTANT=1`, as a line in `signalweave.env`. In Home Assistant add the MQTT integration: broker = the server,
port 8883, user `homeassistant`, password from `secrets/homeassistant.password`. Under **Other settings** set **Broker certificate
validation** to **Custom** and upload `secrets/ca.crt` (without it: "cannot connect"). The server's name or address, as you enter it, must be in the certificate
(`--host` of the install). The entities appear by themselves, on one device named SignalWeave.

**What was tried** (experimental): on 2026-12-26 with Home Assistant 2026.12.3 in a container and made-up data, by `tests/homeassistant_smoke.py`: all 11 entities and a presence
entity appeared over TLS, and agreed with what the API said. Earlier, with 2026.12.2, a presence entity was removed on withdrawal. Not tried: Home Assistant OS, another
computer, a real camera.

The states count real events only: simulated visits and simulated sensors never drive them. The "Data source"
entity says what the last two days hold (`real`, `simulated only`, `mixed` or `none`), so zeros on a simulated-only
first run are not read as a quiet street.

**When nobody was watching** (experimental, ADR-0029): `Vehicle arrivals today` is *unknown*, not 0, if nothing arrived and no real camera is known to
have watched at any time since midnight. `Cameras watched today` says how far to trust the number: `watched`, `partly`, `not_watched` or `unknown`. With
`partly` the real number may be higher. `Vehicles present` is *unknown*, not 0, unless the real cameras are watching now; a number
above 0 is sent also then, as the dashboard shows it, so it may be too low. An automation that compares a number should first check that it is not `unknown`. Except for
presence, every state becomes *unavailable* 10 minutes after core stops sending. All three were seen in the trial above.

**After a restart of Home Assistant** the states are back at once, because the broker keeps the last ones. It keeps them for 3 minutes, so a Home Assistant that is
started when core has been off for longer shows *unavailable*, not old values. If it is started within these 3 minutes, it shows the old values, and its 10 minutes begin
anew: they can then be up to about 13 minutes old before they become unavailable. (Before 2026-12-26 it showed values of any age as new for 10 minutes.)

A device's presence entity is removed from Home Assistant when the consent is withdrawn, or when Forget, Delete or retention
leaves no stored event of it (the removal on deletion is tested in software only). An entity whose events were deleted before
the server had this may stay on the broker.

### Presence does not end by itself
If core stops, a presence entity **stays as it was, "on" too, without end**, also after a restart of Home Assistant: it means "was at home when core last said something",
not "is at home". All other entities become *unavailable* after 10 minutes, so look at one of them. This automation says when core has gone quiet:

```yaml
alias: SignalWeave is silent
triggers:
  - trigger: state
    entity_id: sensor.signalweave_data_source
    to: unavailable
    for: "00:02:00"
actions:
  - action: notify.notify
    data:
      title: SignalWeave
      message: Nothing has come from SignalWeave for 10 minutes. Presence may be out of date.
```

- In an automation that acts on presence, add this condition (template): `{{ has_value('sensor.signalweave_data_source') }}`. For the first 10 minutes after core stopped it cannot
  tell, and up to 13 if Home Assistant was restarted meanwhile.
- The message comes when the state changes. If Home Assistant is started while core is off already, it may not come; the condition holds all the same.

### More states for Home Assistant
Besides the five above, core publishes plain numbers from the needs-attention list: problems standing (`Problems
needing attention`), warnings, nodes and sensors in maintenance, nodes restarting in a loop, `Advisories (worth a
look)` (the count on the dashboard's "Worth a look" list, as an operator sees it), and a
`Needs attention` binary sensor (device class `problem`, on while any problem, warning or advisory stands, so it
never says "all clear" while the dashboard shows an advisory; use the number sensors to tell them apart). Ignored items and what maintenance holds
back are not counted. No text, node or sensor name reaches Home Assistant. Discovery is on the local broker only (MQTT
discovery, retained), as before; nothing is sent to a cloud. Checked in `tests/test_ops_extras.py`, and in the trial above:
a problem turned `Needs attention` on. A problem ends 10 minutes after its cause is gone, here as on the dashboard; `Needs attention` goes off when the last one has ended, and
the numbers say how many stand.

## Metrics (Prometheus)
`GET /metrics` (bearer token, `SW_METRICS_TOKEN_FILE`) now also has, with fixed names and labels from closed lists
(`node` is a node id, `cause` a cause from the lists in docs/EVENT-SCHEMA.md):
`signalweave_attention_status{state}` (one of attention, advisory, checking, ignored, clear; 1 for the current one; `advisory` is what would be `clear` or
`ignored` while an advisory stands, so `clear` is never 1 beside `signalweave_advisories`),
`signalweave_attention_items{node,cause}` (what a person sees, ignored items left out; the server's own items are
`node="server"`), `signalweave_attention_ignored`, `_suppressed`, `_held`, `signalweave_maintenance_active`,
`signalweave_maintenance_targets{node}`, `signalweave_build_info{version}` (always 1; the version the running image was built with),
`signalweave_learning_{anomaly_baseline,hour_of_week,rain_comparison}_ready`
(real data, 0 or 1), `signalweave_advisories{node,cause}`, and, only when a baseline exists,
`signalweave_rf_unusual_bands{node}` (experimental).
`signalweave_coverage_seconds{state}` (`watched`, `not_watched`, `unknown`; experimental) divides the last 24 hours by whether all real cameras were
watched. `signalweave_radio_coverage_seconds{state}` (experimental) does the same for the real radios, and is absent while there is none. A radio here is a sensor that sent a radio reading
or described itself as one: one that only reports its health is left out, though the Radio page lists it.
`signalweave_camera_setup_changes` (experimental) is how many changes to the real cameras, their zones and lines are on record in those 24 hours, a
camera's first report, removal and return, and new detector settings among them; changes of radio settings are not in it. `signalweave_events` counts stored rows: it falls when data expires or is deleted, and says nothing about activity.
Storage: `signalweave_database_used_bytes` (what `SW_DB_WARN_MB` is about), `signalweave_database_bytes` (the file, which
never shrinks), `signalweave_storage_writable` (0 while `server_storage` stands), `signalweave_storage_free_warn_bytes`
and, with SQLite only, `signalweave_database_reusable_bytes` and `signalweave_storage_free_bytes`. There is no digest metric, and the digest is not sent. Reading `/metrics` evaluates the needs-attention list like the dashboard does.

## A second step at sign-in (experimental)
After the password the page asks for a code from an authenticator app on the phone (ADR-0034). How to use it is in the
[handbook](OPERATOR-HANDBOOK.md#sign-in-with-a-second-step). Tested with codes made by the tests, **not with a real app or phone**.

- **It is off** until somebody turns it on, and nobody has to have it. An install that does not use it works as before.
- An admin can ask it of `admins` or `everyone` (Admin, **Sign-in and accounts**). Before you do: turn on your own, sign in with it once, have the recovery codes on paper, and
  see that the server's clock is set by NTP (`timedatectl`). Password-only sessions of those concerned end at once.
- The server's clock and the phone's may differ by about half a minute. Recovery codes do not depend on a clock.
- 5 wrong codes in 5 minutes, or 20 in a day, stop the app's codes of that account for that time. A recovery code still works, and a new password from an admin ends it.
- API tokens go on when a second step is turned on. Look through the list then, and revoke what you do not know.
- The audit log has "Right password, and a code was asked for" with the account and the address: once a day for each address, at most 5 addresses. Your own sign-ins make it too. From an
  address that you do not know, with no "Signed in" after it, it means that somebody has the password.
  **No such record does not mean that nobody has it.** "Signed in" has no address, so compare the times. Behind a container port the address can be that of the gateway for everybody: then your
  own sign-in can make the only record of the day.
- While core cannot write its audit log, nobody can sign in, as before. No code is used up by trying.
- It does not protect against a false page that passes the code on at once. Look at the address, and trust the CA certificate instead of clicking a warning away.

### Lost phone
From the easiest to the last resort. Nobody is locked out for good as long as somebody can use a shell on the server.

1. **Two** recovery codes: one to sign in, one more for **Your sign-in**, **New recovery codes**. That gives eight, without the phone. Write them down, and use one of them for
   **Change to another phone**. In this order, because a change that is not finished within 10 minutes, or whose window is closed, uses its code up.
   With only one left, signing in alone leads nowhere: you are in, but new codes and another phone need a code. If you are signed in somewhere, use the last one there for **New recovery
   codes**. Else go on with 2 or 3.
2. Another admin: Admin, **Sign-in and accounts**, **Reset**. It ends the sessions of that account, so the lost phone is signed out too. API tokens that the account made go on
   working: revoke them if whoever has the phone may have seen one. **Sign out everywhere** alone is not enough: the app on the lost phone still shows good codes.
3. On the server, for the first admin: `python3 scripts/signalweave_init.py --reset-second-step`. For any account (the container's name may differ: `podman ps`):

```sh
podman exec signalweave_api_1 python -m signalweave_api.users second-steps            # who has one, and who must
podman exec signalweave_api_1 python -m signalweave_api.users second-step-off NAME    # the password alone signs in again
podman exec signalweave_api_1 python -m signalweave_api.users second-step-rule nobody # ask it of nobody
```

The last one is for a server whose clock is wrong and cannot be put right now, while the rule keeps out everybody who has none. The audit log gets a record of both, or the command says that it
could not. If the disk is full, make room first: turning it off has to write too. If the command says that the accounts cannot be written, nothing was changed.

A new password for an account that exists: another admin gives it in the dashboard ([Accounts and passwords](#accounts-and-passwords-experimental)), or on the server. It keeps the role, and it does **not** remove the second step:

```sh
podman exec -it signalweave_api_1 python -m signalweave_api.users add NAME
```

**Somebody else turned on a second step for your account.** Whoever knows a password can do that while the account has none, also if nobody has to have one. You then cannot sign in, or are
signed out. Do both, in this order: the new password above, then `second-step-off NAME` (or **Reset** by another admin), and turn on your own at once.

**After a stolen backup or accounts file** a new password is not enough: the file has the keys of the apps. For everybody a new password, and **Change to another phone** or
`second-step-off`.

## Accounts and passwords (experimental)
Everybody changes their own password in the dashboard: **Your sign-in**, **Change your password**. The other devices are signed out, and the page goes on with a new session, so a copied one ends too. An admin does the rest under **Admin, Sign-in and accounts** (ADR-0042): **New account...**, and beside
each other account **Change...** with a new password, another role, *Sign out everywhere* and *Delete*. Each asks for the admin's own password, and a code if there is a second step, and is in the audit log with who did it, for whom and from where. No password is.

- **A password that an admin gives is good for one sign-in**: the page then asks the person for one of their own, which the admin does not know. Until then the list says "Has not chosen a password yet". Give it only to that person. Whoever uses it first has the account.
- A new password keeps the role, the places and the second step, and signs the account out. If the phone is lost too, press **Reset** as well.
- Nobody can delete, demote or sign out the own account there: so one admin is always left. Another admin does it. The command refuses to delete or demote the last admin who can sign in.
- Another role keeps the password and signs the account out. A viewer that sees only some places gets another role only after **Places...**, *Let it see everything*.
- API tokens end when the admin who made them gets a new password (also by their own change), another role, or is deleted. *Sign out everywhere* does not end them.
- New names have up to 64 Latin letters, digits, spaces and `. _ @ ' + -`. One that could be taken for a name that is there (`Ann` and `ann`, `bill` and `bi11`) is refused. Accounts from before keep their names.
- If an answer was lost, look at the list. Trying a new password, a role or a deletion again does nothing twice: it says that the account was changed since. A new account says that there is one of this name. *Sign out everywhere* is done and recorded again, which does no harm.
- If the answer to a password of one's own was lost: sign in with the new one first. If it is refused, the one before still holds.
- While the audit log cannot be written (a full disk), nothing of this is done. The command then still works, and says that there is no record.

The same on the server, by the same rules, also when nobody can sign in (the container's name may differ: `podman ps`):

```sh
podman exec -it signalweave_api_1 python -m signalweave_api.users add NAME --role admin   # a new account, or a new password and this role
podman exec -it signalweave_api_1 python -m signalweave_api.users add NAME --given        # the same, and the person has to choose another at the next sign-in
podman exec signalweave_api_1 python -m signalweave_api.users delete NAME
podman exec -it signalweave_api_1 python -m signalweave_api.users only-admin NAME        # everybody else is shut out: see below
```

Without `--given` the password you type counts as the person's own. An older version does not know given passwords: while one runs after a rollback, such a password signs in as any other. After the next upgrade the page asks for another one again.

### After an admin's password was stolen
You do not have to find out first what the thief did. Do these steps in this order. Step 1 stops the thief, also one who is at work right now.

1. **On the server, make yourself the only one who can sign in**, with your user name in the quotes and a password that only you know (the container's name may differ: `podman ps`):

   ```sh
   podman exec -it signalweave_api_1 python -m signalweave_api.users only-admin 'NAME'
   ```

   If your name has an apostrophe in it, put it in double quotes: `"o'x"`. The command asks for the new password twice, and says "the only one who can sign in". If it also says ATTENTION, there was no account of this name. Look at the spelling, and if it was wrong do it again with the right name; if it was right, the thief had deleted your account, and you go on with the new one.
   If it says that nothing was changed, it says why: do what it says. If the accounts are "in use", `podman restart signalweave_api_1` and do it again at once. Once it says "the only one who can sign in", every other password, every session and every API token is worthless, all at once. You are an admin, whatever the thief made of your account. Your second step is off and nobody has to have one, because a thief may have set
   them up. The other accounts keep their roles and places, and wait for a new password from you.
2. **Sign in, and go through the list of accounts** under **Admin, Sign-in and accounts**:
   - **Delete** the accounts that you do not know (**Change...**, *Delete the account*).
   - **Compare the role and the places** of each of the others with what they should be: the thief may have changed them.
   - Then give each person who stays a **new password** (**Change...**). Tell it face to face, or by a call to a number that you know. Press **Reset** if the account has a second step that this person did not turn on; who did turn it on makes **New recovery codes** after signing in.
3. **Turn on your second step again**, with new recovery codes on paper, and ask one of all admins ([how](#a-second-step-at-sign-in-experimental)).
4. **Look at what the thief changed beside accounts.** None of it is undone by the steps above:
   - First **how long data is kept**: a shorter time goes on deleting until you set it right.
   - Quiet hours, alert rules and the address that alerts go to; ignored items and maintenance in *Needs attention*; forgotten nodes and removed cameras. Each of them can keep the site silent.
   - The settings and versions sent to nodes, and what may be collected.
   - **Admin, Audit log** says who did what: *changes of accounts*, then *all records*, with **Older records** back to the day on which it may have begun.
5. Make new API tokens for the tools that you use.

If the dashboard does not let you in ("too many attempts" is also what somebody else at the same address can cause), do step 2 on the server. Take the names as the first command prints them, with their quotes if they have some:

```sh
podman exec signalweave_api_1 python -m signalweave_api.users second-steps                       # all accounts with their roles
podman exec signalweave_api_1 python -m signalweave_api.users delete NAME
podman exec signalweave_api_1 python -m signalweave_api.users second-step-off NAME               # if the person did not turn it on
podman exec signalweave_api_1 python -m signalweave_api.users places NAME                        # what a limited account sees
podman exec -it signalweave_api_1 python -m signalweave_api.users add NAME --given --role viewer  # a new password, and the role that it should have
```

Steps 3 to 5 need the dashboard. If somebody keeps you out with wrong tries, let only your own computer reach its port until you are done, with a rule in the server's firewall.

**A backup from before step 1 has the old passwords**, the thief's too. If you restore one, do step 1 again before anybody can reach the server.

**Nothing brings back** what was deleted, or takes back what the thief saw or exported. If the thief may also have the server, a backup or the accounts file, this is not enough: see "After a stolen backup" above.

## Accounts that see only some places (experimental)
A viewer can be limited to the zones and lines that you give it (ADR-0041). It then has Overview, Activity with the report, and History, all made only of what was seen in these places, and its own sign-in. It has
nothing else: no list of problems, sensors, radio, weather, picture or export.

It also has the [saved alerts](PI-OPERATIONS.md#saved-alerts) of its places, as banners and as alert history, and cannot change them (experimental). It is shown the rules
about what a camera or a contact reports, anywhere or in one of its places, with the matches there alone, and the quiet hours.
It is shown no rule about system problems or enrolled devices. Rules are made by operators for the whole site: the hours, days
and kind of a rule "anywhere" are shown to it too. **Alerts that are sent to an address or by mail are not limited**
([ALERTS.md](ALERTS.md)): do not give such an address or mailbox to somebody who is to see only some places.

An admin does it in the dashboard: **Admin, Sign-in and accounts, Places...** beside a viewer. The window lists the zones and lines by camera, with those that the account has and that are not there now, and says how many were given to nobody. *Tick all of
this camera* gives those of now: a zone drawn later is not among them. It asks for your password, and a code if you have a second step. If another admin changed the account since you opened the window, nothing is written and you are told to look again.
*Let it see everything* takes the limit away, from a viewer only. *New account that sees only some places* makes a viewer that is limited from its first moment, and that chooses its own password at the first sign-in.
After an admin's password was stolen: [what to do](#after-an-admins-password-was-stolen).

The same on the server, by the same rules (the container's name may differ: `podman ps`):

```sh
podman exec -it signalweave_api_1 python -m signalweave_api.users add guest --limited   # a new account, with no place yet
podman exec signalweave_api_1 python -m signalweave_api.users places guest --add porch porch-cam Drive   # node, sensor, zone or line
podman exec signalweave_api_1 python -m signalweave_api.users places guest              # what it sees, and what it was not given
podman exec signalweave_api_1 python -m signalweave_api.users places guest --remove porch porch-cam Drive
podman exec signalweave_api_1 python -m signalweave_api.users places guest --unlimited  # sees all that viewers see again
```

- `--add` on an ordinary viewer limits it. Every change signs the account out everywhere. A new password keeps the limit. An account that is limited cannot become an operator or admin before `--unlimited`.
- A command that would change nothing signs nobody out. Taking away a place that the account does not have is an error. If the events database cannot be read, `places NAME` lists what was given, says that it was not checked, and ends with status 1.
- Only what viewers are shown at that moment can be given: a new camera has to report first, and a masked zone cannot be.
- **A new or renamed zone is not shown until you give it.** A place that is masked or gone is not shown, and is again when it comes back under the same name on the same camera. So **do not use the name again
  for another place**: the account would see that one. The editor of zones and lines names the accounts that will see it before such a name is sent, and *Revert* and the choice of another sensor name those who have places on that camera. It cannot warn of a name that is written into the node's own settings file.
- Every total is one of its places together. A camera counts as missing only for the time in which one of them is, or was, a zone of it (for a line: a line of it).
- **While a zone that you gave is not shown** (masked, renamed, or its camera silent for a week), no total says 0 or "complete": a count of 0 reads "–", "?" or an empty number, no day is called unusual, and the learning
  progress stands still. If the place is gone for good, take it away with `--remove`. A line or a door that is not shown does not do that to the visits, if it was no zone in that time.
- What it does not hide: places next to each other tell of each other, a zone over the whole picture is the whole camera, and files and pictures of the screen stay where they are. Whoever has an operator's or
  admin's account, the server or a backup sees everything. Alerts on a phone, Home Assistant and `/metrics` are for the whole server.
- **While a version from before this runs, such an account cannot sign in.** `rollback` says so. After the next upgrade it works again, **if that version did not touch the account.** Do not give
  it a new password there, and do not delete it and make it anew: with that password it sees everything there, and after the upgrade **nobody can sign in as it** until you decide. `places NAME`, `second-steps` and the list under
  Admin say so, and the audit log records each try as `auth.shut`. The same holds if the accounts file is damaged, so that places are left but not the row that says "limited": then only `add NAME` mends it, and `--unlimited` is refused before that. For the same person, `add NAME` sets a new password and keeps the places, which it prints: take away what a new person of that name is not to see. `places NAME --unlimited`
  lets the account in with the password it has, and everything that its role sees.

## API tokens for your own tools (experimental)
With a token a tool of yours reads from the API without an account (ADR-0033). It can only read. Tested with made-up data, `curl`-like requests and
one [sensor in Home Assistant](#example-a-sensor-in-home-assistant), not with Grafana or another real tool.

An admin makes one on the Admin view, under **API tokens**, and enters the password again, and a code if the account has a second step. The token is shown once.

| Choice | Default | Meaning |
|---|---|---|
| Sees | a viewer's view | or an operator's. Never an admin's. Masked zones and protected places are left out as for a person with that role |
| Only some places | not ticked | zones and lines that the tool is limited to, [see below](#a-token-for-some-places-only); a viewer's view only |
| Single events | no | without it a token reads only figures and states: totals, and how the sensors, nodes and the server are. No event of what happened there, nor its time |
| Ends after | 90 days | 7, 30, 90 or 365 days |

| With | It may `GET` |
|---|---|
| any token | `/api/summary`, `/api/digest`, `/api/progress`, `/api/report`, `/api/range`, `/api/sensors`, `/api/sensors/timeline`, `/api/attention` |
| an operator's view | also `/api/nodes`, `/api/storage`, `/api/rf/baseline` |
| single events | also `/api/events`, `/api/history`, `/api/history/choices`, `/api/alerts/history` (what the rules matched, with times), `/api/rf` (single radio measurements) |

Everything else answers 401, also in later versions unless a route is opened on purpose. **An operator's view with single events reads who is at home and
where the site is.** Without single events, two answers are shorter than for a person: `/api/sensors` and `/api/sensors/timeline` go by what a sensor
reports of its own health, not by its last event (a sensor that never does is left out), and `/api/storage` leaves out how many events there are of each
kind. **The totals still tell something of when.** `/api/summary` says how many vehicles were there at once in each of the last 48 hours with traffic (`occupancy`), so also the
hour of a past arrival. After a single visit `dwell_median_s` is how long that one stayed. A tool that asks every few seconds sees a total rise, and so
about when; and it sees about when the view of a camera began or ceased to be dark or blocked, though those notes are given by whole hours. Hours and days are those of the site's time zone: such a token gets 403 for another `tz`, because hours that begin elsewhere would narrow it
down, and its last 35 days (or any number) begin on the hour. A chart of the radio (Grafana, Home Assistant) needs **single events**: each of its points is one measurement.

### A token for some places only
Tick **Only some places** and choose zones and lines, for a tool that is to know of the gate and nothing else (experimental, ADR-0033; tested with made-up data).
It reads what an [account limited to these places](#accounts-that-see-only-some-places-experimental) reads, of these routes: `/api/summary`,
`/api/digest`, `/api/progress`, `/api/report`, `/api/range`, and with single events `/api/events`, `/api/history`, `/api/history/choices` and
`/api/alerts/history`. Sensors, the list of what needs attention and everything else of the tables above answer 403.

- The places are those that viewers are shown when the token is made, and they cannot be changed: make another token. A zone that is drawn later is hidden
  from it. One that is masked or gone is not shown while it is so, and the answers say what they cannot know.
- A zone that is drawn again under a given name is shown to it. The editor of zones warns of accounts that have the name, **not of tokens**: look at the list of
  tokens before you use a name again.
- It hangs on the admin who made it, as every token does, not on an account that is limited to the same places.
- Through the API: `"places": [{"node_id": "...", "sensor_id": "...", "places": ["Gate"]}]` in `POST /api/tokens`. The answer lists what was given. A
  version from before this ignores `places` and makes a token for all that a viewer sees: check that the answer has them.
- A version from before this refuses such a token, and it works again after the next upgrade. Its list shows the token as an ordinary viewer's.

Keep the token in a file, not on the command line: other users of the machine can see that, and the shell keeps it. In bash:

```sh
umask 077
read -rsp 'Token: ' TOKEN     # paste it; nothing is shown
printf 'Authorization: Bearer %s\n' "$TOKEN" > ~/token-header; unset TOKEN
curl --cacert ca.crt -H @"$HOME/token-header" https://signalweave.lan:8443/api/summary
```

Use your server's address, and its `secrets/ca.crt`. Without TLS anybody on the network can read the token on the way.

### Example: a sensor in Home Assistant
In `configuration.yaml`, with the token in `secrets.yaml` as `signalweave_token: "Bearer ..."`. Then restart Home Assistant.

```yaml
rest:
  - resource: https://<server>:8443/api/summary?days=1&source=real
    headers:
      Authorization: !secret signalweave_token
    verify_ssl: false
    scan_interval: 300
    sensor:
      - name: Vehicles in 24 hours by the API
        value_template: "{{ value_json.arrivals_by_day.values() | sum }}"
        availability: "{{ value_json.coverage.some_s > 0 or value_json.arrivals_by_day.values() | sum > 0 }}"
```

- With a token without single events the 24 hours begin on the hour, so it counts those of up to 25 hours.
- It is *unavailable*, not 0, if nothing arrived and no camera was watching at any time (`some_s`: seconds in which at least one was). If only some of the time or some of the cameras were watched, the real
  number may be higher; `coverage.state` says so.
- `verify_ssl: false` is there because this kind of sensor has no setting for a certificate authority of your own. **Home Assistant then does not check whom it gives the
  token to**: somebody on your network who can redirect its connections could read it. So give it a viewer's token without single events. If that is not
  acceptable, use the [MQTT states](#home-assistant), where the certificate is checked.
- Tried on 2026-12-26 with Home Assistant 2026.12.3 and made-up data (`tests/homeassistant_smoke.py`). With `verify_ssl` left on it refused the server's certificate.

- Only the header `Authorization: Bearer ...` is read. A token in an address or a body does nothing. Beside a token a cookie is ignored.
- 401 `token not valid`: unknown, ended or revoked. The answer does not say which; the list on the Admin view does. 403: the token's view or choices
  are not enough. 429: more than 60 requests in a minute; `Retry-After` says how many seconds to wait.
- A token ends on its date, when an admin revokes it, and when the admin who made it gets a new password, is no longer an admin or is deleted. There can be
  20 at a time. One that is over stays in the list for 30 days and is then deleted
  (while the API runs, within about an hour). One that was made while the server's clock was more than 5 minutes ahead is refused, and works once that time comes. So if a good token is suddenly refused like this, check the server's clock first, and
  revoke the token only if the clock is right. A clock that is far ahead makes tokens end early, and can delete them: it has to be wrong at two looks in
  a row, 5 minutes apart after a start and an hour later on. Nothing is opened by that; make new tokens.
- The audit log says who made and revoked a token. If it cannot be written, revoking works all the same and is recorded later, within an hour after it can be, with
  the time of the record. The log records its first use from each address each day, at most 5 addresses, and refused ones likewise
  (for each token, and for all unknown ones together, one at a time: of many at once some are left out). If the first use of a day cannot be recorded, because the disk is full or core is busy, the answer
  is 503. `/api/attention` is the exception: it answers all the same, because it names that problem. A refusal is always 401.
  Behind a container's port the address can be that of the gateway.
- Backups and snapshots have no tokens: after a restore, make new ones. An upgrade or a rollback that keeps the accounts file keeps them. A version from
  before this one refuses them, and they work again after the next upgrade.
- If nobody can sign in, on the server: `podman exec signalweave_api_1 python -m signalweave_api.users tokens` lists them, and the same with
  `revoke-token <id>` revokes one (the container's name may differ: `podman ps`). The audit log says that a command on the server did it. If it cannot be
  written, the command says so, and the API writes the record when it can.
- A token that is not limited to places reads what every viewer sees, or an operator, whichever account is meant to use the tool.

These tokens do not open `/metrics`, and the metrics token opens nothing else. The audit log records the first use of the metrics token from each address
each day, at most 5 addresses (experimental). The scrape is answered whether or not that record can be written. The server's own check after an upgrade
(`server_upkeep.py`) reads `/metrics` with this token from inside the container: it appears as `127.0.0.1` and takes one of the 5 for that day.

## When the edge keeps crashing (the loop guard)
The service manager restarts a crashed edge; the edge slows its own crash loop. It keeps a small file next to the spool
(`SW_RESTART_GUARD_FILE`, default `<spool>.restarts`) with its recent starts. A stop by SIGTERM (`systemctl restart`,
`podman stop`) is clean and counts for nothing; a crash, a kill or a power cut does. From the third unclean start in 30
minutes the edge waits 10 seconds before it opens the broker or any device, then 20, 40, up to 300 seconds, and says so
once in its log. The next `node.status` carries `restarts_recent` and `restart_backoff_s`, and the dashboard shows an
advisory, "started again after a crash N times in the last 30 minutes", with one step: read the log once. It is not an item
of the list (no ignore, no history), is left out while the node is silent or in maintenance, and goes when the node has run
30 minutes without a crash.
- A configuration the edge cannot use exits with status 78. The example unit has `RestartPreventExitStatus=78`, so
  systemd leaves it stopped (the node then shows as offline); a compose restart policy ignores that and restarts anyway,
  with the same back-off. A file that cannot be read or written means no back-off, with one log line.
- A plugin that failed a sandbox check (a required layer missing, as on stock Raspberry Pi OS without Landlock) is not
  started again by the edge until the edge itself is restarted: its sensor stays failed and the list says so.
- The advisory needs a `node.status`, and the edge sends the first one on its first tick after it has started. A crash
  before its first status (an unreadable configuration, an adapter that cannot be built, broker setup) is counted in the
  restart file and slows the loop, but is never reported to the core: the dashboard shows no advisory, only `node_offline`
  after about 15 minutes. Read the edge log (`journalctl -u` or `podman logs`) for those.
- Not claimed: no measurement of how it behaves with a real failing device on a Pi.

## Baseline drift (experimental)
When the last 14 usable days of real arrivals are off from the weekday medians of the history before them by at least
half, in both of their two weeks, in the same direction, and by at least 20 arrivals, the Overview shows an advisory
"The usual-hours baseline may be out of date". It needs 28 earlier usable days; days with a camera outage and today are
left out of both sides. It says the baseline may no longer describe the site (a camera moved, a different detector, a new
use of the street), not why, and it does not reset anything: the baseline follows by itself as new weeks are counted.
Computed at most every 5 minutes. The thresholds are judgement, not tuned on real data.

## Unusual RF bands (experimental)
`GET /api/rf/baseline` (operator) compares the last hour of a node's `rf.band_power` readings with that node's own median
for the same UTC hour over earlier days (at least 7 days, at least 3 readings) and returns a card such as "Band x is
about 15 dB louder than usual for this hour (UTC)". Receive-only and summary-only: it reads the stored band summaries,
never samples or payloads, and names no transmitter. Real readings only, last 21 days. No accuracy, range or detection
claim; it stays experimental until a real run is recorded in research/HARDWARE-BENCHMARKS.md.

## When a node does not report
- The edge log (`journalctl --user -u signalweave-edge-<node>`, or `podman logs`) says why it cannot use the broker, once, and
  again when the reason changes: the name does not resolve, the connection is refused or times out, the broker's
  certificate is not accepted (wrong CA file, or an address the certificate does not list: the reason is quoted),
  or the TLS handshake works and the broker then refuses the login. When it recovers it says "the broker
  connection is back". It never prints a password or key.
- A settings command the node refuses (bad signature, wrong node, expired, replayed) is logged at the first
  refusal and at the 10th, 100th, and so on, with the count. The counts are also in the node's `status()`.
- Each edge process reports about itself (`node.status`) at start and every 5 minutes: whether it takes settings
  pushes, refused commands, and its spool backlog. The dashboard's Nodes table (Admin, operators and admins) shows
  the latest report, and marks it silent after 15 minutes. Silence is judged on the report's own timestamp, so a
  node whose clock is more than 15 minutes slow reads "silent" while it is running. A fast clock does the
  opposite: a node that stops reads "silent" late, by as much as its clock is ahead (up to about 1 h, beyond which
  core does not store its events). After a clock fault, reports core had deferred are stored over the following hours
  as their times come due. Late ones do not replace newer ones: each report carries the process run and its number
  within that run, and the table shows, for the run of the latest arrival, the highest number among the last 12
  arrivals. A late report from an earlier run (the edge restarted in between) can still show until the next current
  report arrives, and reports from an edge too old to send these numbers count by arrival alone, so for those the
  table can flip between old and current. After 7 days without a report retention removes the last one, and the node
  reads "unknown" again.
- So a pending settings command reads "this node has settings pushes switched off" (started without
  `SW_COMMAND_KEY`: it ignores commands without answering) or "node silent since ..." (offline, or it cannot
  reach the broker). For a node that has never reported (an older edge) the server cannot tell the two apart, and a
  command unanswered for two minutes reads "no answer (node offline, or its settings pushes are off)".
- Upgrade core before edges: an older core rejects `node.status` and records each one in its audit log; other
  data is not affected.

## Needs attention

The top of the dashboard's Overview says "Nothing is currently flagged" (or, with an advisory standing, "No problem is flagged, but there are advisories below"), or lists what is wrong, grouped by node, each with one sentence and
one step to take. It needs no log reading; the same list is `GET /api/attention` (any signed-in user). Rules:

- A problem is listed only after it has lasted a while (a failed or erroring sensor 1 minute, a degraded one or a
  backlog 5 minutes; a node is offline only after 15 minutes of silence), and is removed only after it has been gone for
  10 minutes. These times are choices, not measurements.
- Flap rule: bad reports (failed or degraded) separated by ok stretches shorter than 5 minutes are one episode, and the
  item is listed once the bad time inside the episode adds up to the raise time. A sensor that is bad 240 s in every
  300 s is therefore listed (once, with one id); a single short blip is not. A raised item stays one item through the
  flapping and is removed only after 10 minutes of ok.
- A node that has been seen stays "offline" until it reports again, however long it is silent: 7 days of silence, or
  retention removing its old status reports or all its events, does not turn it healthy, and it still counts in
  `nodes_seen`. "Nothing is currently flagged" is shown only when no node is silent and no item is raised. An admin can ignore such
  a node (up to 168 hours; it is shown under "Ignored", never as "Nothing is currently flagged") or forget it (Looking
  after nodes, below).
- Likewise a sensor that is on the list (failed, erroring or quiet) stays there, whatever the age of its last health
  report, until it reports ok again; an edge sends health only when a state changes. Only an admin ignore (up to
  168 hours) stops showing a sensor that was removed for good. "Nothing is currently flagged" is not a promise: a
  problem is shown only after the raise time above, and a sensor whose health says ok while its data has stopped is
  not detected.
- When a node reports again its "offline" item is hidden at once and its sensors' own items are listed (and no longer
  counted as hidden).
- Time. Order is the order in which events reached core, never a node's timestamp: the latest report of a sensor is the
  last one to arrive, so a node whose clock steps back (or is far behind) neither hides a failing sensor nor makes a
  recovered one look failed, and a live node with a wrong clock is not shown as offline. Durations (raise, hold, silence,
  ignore expiry) run on core's own clock, the time each event was received: the wall clock, or, on a lab core
  holding simulated data received with a clock more than an hour ahead of it, the receipt time of the newest event. A node's timestamp
  is never compared with another node's or with core's clock. Audit records keep the wall clock. A node silent for
  15 minutes is measured from its last arrival; a sensor health report older than 7 days from a sensor that is not
  on the list does not count as that node's last sign of life (its status reports do).
- A node with a wrong clock. Core does not store events stamped more than an hour ahead of its own clock (it defers
  them), so such a node looks silent. While core has deferred events of a node in the last 15 minutes (it notes one every
  5 minutes) and has stored none of its events since, the node is listed as "clock seems wrong" and not as "stopped reporting" (its fix is the clock, not power); the silence is still tracked,
  the offline item is hidden behind the clock item, and the clock item hides the node's sensors with a count, as an
  offline node does. When the node stops sending altogether (power lost), the clock item ends after 15 minutes and "stopped reporting"
  shows; when core stores an event of the node again, the clock item ends at once. A node that core has only ever deferred is listed too.
- Core being away. Silence is measured on core's receipt clock, which cannot tell a quiet node from core not looking.
  When core restarts after downtime, is suspended, or its clock is set forward or back by 5 minutes or more (or it
  stores reports that are ahead of its clock), every node and sensor counts as last heard at that moment, and a sensor
  or backlog report from before the gap counts as starting then (the gap is not time spent failing): nothing is
  reported offline or quiet because of the gap, and a node that really is silent is reported 15 minutes after it. The
  list says "checking" meanwhile, never "Nothing is currently flagged". The
  list uses the wall clock on a production core; a clock that was ahead and is put right does not hide a dead node. A
  sweep of retention right after core was away for longer than the retention period can remove a silent node's reports
  before it is noticed; that is not detected.
- Retention. Health and status reports are kept for the retention period from when core received them, whatever
  their own timestamp says (a node that boots with no clock stamps 1970 and must not vanish). Pruning old events never ends an item that was raised: a node whose events were all removed stays offline
  and keeps the sensor and backlog items raised for it; a sensor with no stored health left keeps its item.
- While a node is offline, one "node offline" item stands for it and its sensors' items are hidden, with a count.
- Several nodes silent together. When at least 2 nodes, and at least half of the nodes heard from in the last day, stop
  reporting within 5 minutes of each other, the list shows ONE item for the server ("Several nodes stopped reporting at
  about the same time", cause `ingest_silent`, grouped under no node) whose one step is to check that the broker and core run
  (`podman ps`, `podman logs`, restart what is not); the nodes are not each told to check their power: their items are
  hidden under it with a count. When one of them reports, the item goes into its 10 minute hold, which keeps the
  others hidden; the nodes that are still silent then show their own "stopped reporting". Core does not record that
  its broker connection is down, so a broker that is down while only one node was talking is a single node item; when
  it is the only node core knows, its fix step names the broker and core first. When at least 2 nodes (and half of those known)
  have events deferred as stamped in the future at once, core's own clock is the likely cause: one `server_clock` item, with
  their `clock_suspect` items under it with a count. With only one node known the two causes cannot be told apart, so its
  `clock_suspect` fix step also says to check the date and time on the server.
  The same silence gives the same answer whether or not core was running when it began: nodes whose last reports came within
  5 minutes of each other before a gap in core (below), and that have said nothing a full window after it, are the server item
  too, not one "check the power" item each (several nodes quiet at once and still quiet once core is back point upstream of them
  more than at several separate power losses). A node that reports after the gap is not part of it.
- Absence of evidence is never evidence of recovery. An item for a silent node or sensor, and the server item,
  ends only when that node or sensor (or a member node) reports again, judged by arrival order at core and never by a
  time: core being away, a restart, a suspend or a clock step does not clear, hold or hide it (an item that was on the
  list before the gap is still there, with its own fix step, after it).
- After core was away (restart after downtime, a suspend, its clock set forward or back by 5 minutes or more) the list
  is not "Nothing is currently flagged" about nodes it has not heard from since: it says "checking", in one line, with
  the time it can say more (15 minutes after core resumed, or earlier when every node has reported). Items already
  on the list stay and are listed as before. A node that is dead for days, and a site power cut that took the server and
  the node together, therefore never read as all clear.
- Core's own clock. When it is stepped back by more than a second, the times the list stored (since when an item has
  been listed, how long a clear hold has run, when an ignore ends) move with it, so a step does not keep a resolved
  item on the list or an ignore beyond its time; when core was away (forward by 5 minutes or more), only the clear
  holds move forward: time core was not looking does not count towards clearing.
  The same goes for the two other times the list reads: when core last recorded a node's far-future clock, and when the
  newest refused settings command was issued (the list keeps its own copy of each and moves it with the step), so a
  node that loses power just after a step back is offline after 15 minutes, not "clock wrong" for the length of the step.
  The table of every time the list keeps is in the `attention.py` docstring.
- An admin can ignore an item for 1, 24 or 168 hours (the dashboard offers 24). It comes back when the time is up, and an
  ignore ends when the cause clears, so a problem that returns is shown. Ignoring is stored in core's database and
  written to the audit log (`attention.ignored`, `attention.unignored`). An ignored item still stands, so the API's
  `status` is `ignored` (not `clear`) while only ignored items are listed; `clear` means nothing is listed at all.
- **Maintenance** (an admin; a viewer can see it) is for taking a node or one sensor offline on purpose: moving a node,
  swapping a camera, a power cut. It is not ignore. Ignore acknowledges one item that stands and ends when its cause
  clears; maintenance names a node (whole, with its sensors) or a sensor and ends only by its time or by an admin.
  Set it on the Overview (node or sensor, 1, 4, 8 or 24 hours) or `POST /api/attention/maintenance` with
  `{"node": ..., "sensor": ... (optional), "minutes": ...}`; the bounds are 15 minutes (the silence that makes a node
  offline) to 24 hours, default 240 minutes, and `GET /api/attention/maintenance` returns them. Setting it again replaces
  the time; `POST /api/attention/maintenance/end` with `{"node", "sensor"}` ends it early. While it lasts the panel
  lists it as "In maintenance until <time>" (fixed text, with a count of what it holds back), not as a problem, and the
  node's items (a sensor's, for a sensor) are left out of the list and of its counts, and the node is not counted
  towards a server-wide item (`ingest_silent`) or "checking". The list itself keeps tracking: nothing is cleared,
  raised late or lost by maintenance, so when it ends what still stands is on the list at once with its true start
  time, and a sensor that is still failing is raised as usual. Maintenance never holds back `node_conflict`,
  `clock_suspect`, `server_clock` or `ingest_silent` (taking a node down does not explain a second install, a wrong
  clock or a server-wide cause); privacy drops are not on this list at all. It is stored in core's database, moves with
  a step of core's clock like an ignore's time, and is audited (`attention.maintenance_started`,
  `attention.maintenance_ended`; the end by its own time is not a record, the start says how long). It is a judgement
  about how long an operator needs, not a measured value (ADR-0019).
- Core updates the list every 30 seconds while it runs, so the times above hold without anyone opening the dashboard.

| Item says | Cause | What to do |
|---|---|---|
| The node has stopped reporting | `node_offline` | Check that it is powered and on the network, then that its edge service runs (`systemctl --user status signalweave-edge-<node>`, or `podman ps`); with only one node known, check the broker and core on the server first. |
| Several nodes stopped reporting at about the same time | `ingest_silent` | On the server, check that the broker and core run (`podman ps`, `podman logs` on each) and restart what does not; see "When a node does not report". |
| Two installs seem to be using this node name | `node_conflict` | Give each install its own node id in its `edge.toml`; see ADR-0016. |
| The sensor has failed | `failed` | Restart the edge service; if it fails again, read its log once (`journalctl --user -u signalweave-edge-<node>`). |
| The sensor's adapter reported an error | `adapter_error` | The same. |
| The device cannot be found | `device_missing` | Check that it is plugged in and shows up on the node (`ls /dev/video*`, `lsusb`), or that the file the sensor reads exists, then restart the edge service. |
| The sensor cannot reach its device or source | `device_unreachable` | Check the device's cable and power, or that its network address (a camera stream, gpsd) can be reached from the node. A restart does not help until that is so. |
| Not allowed to open its device | `permission_denied` | Add the edge service's user to the device's group (video, plugdev, dialout), then restart it. |
| The node could not read its saved settings, so it switched this sensor off | `state_unreadable` | In Admin, under Sensors and their adapters: Enable, or Keep off if it is to stay off. Then check its zones and what is chosen for it. The node's log says why the file could not be read. |
| This camera keeps sending the same picture | `picture_frozen` | Unplug the camera and plug it in again, or restart it if it is on the network. If it stays, restart the edge service. Only for cameras with `view_checks = ["frozen"]` (experimental). |
| The sensor is failing some readings | `degraded` | Wait a few minutes; if it stays, check the device and cabling. |
| The sensor has gone quiet | `no_data` | Check that the device is connected and the edge service runs. |
| The node's clock seems wrong | `clock_suspect` | Turn on time synchronisation on the node (`timedatectl set-ntp true`) and restart the edge service. |
| Several nodes' events are held back as stamped in the future | `server_clock` | Core's own clock is probably behind (not each node's): on the server check the date and time, turn on time synchronisation, and restart core. |
| The node holds events it cannot deliver | `delivery_backlog` | Check the network between node and server and that the broker runs. |
| The node did not accept the last settings change | `push_refused` | By the reason the node or core gave: the change is not one the node supports (send a supported one); the node's clock is wrong (set it); the node failed to apply it (read its log); core has no key for the node; or, when it ran out of time with remote settings off, check that the node was started with `SW_COMMAND_KEY`. Then send the change again. |

## Storage trouble
Shown under "Worth a look" and counted by the metrics and Home Assistant (ADR-0025). Except for the first, operators and
admins only.

| Shown | `cause` | What it means and when it ends |
|---|---|---|
| Problem: the server cannot write to its database, or it is damaged | `server_storage` | Nothing new is stored and the nodes keep their events. The list of problems stays as it was, because the silence of the nodes is then the server's doing. Core's container reads unhealthy: its ready file is there only while core is subscribed and can store. It ends by itself when core stores an event, or when writing works and nothing has failed for two minutes; the list then says "checking" until the nodes have been heard again |
| The server's disk has N MB left | `disk_low` | Less than `SW_DISK_WARN_MB` (default 1024) is free where the database is. Core logs it too, once an hour. Not available with PostgreSQL |
| Alerts to the address are not being delivered | `alert_delivery` | The last 3 or more attempts to send alerts failed; the text says why. See [Alerts](ALERTS.md#if-it-does-not-work). Ends with the next message or test that is accepted |
| Alerts by mail are not being delivered | `alert_mail` | The last 3 or more attempts to mail alerts failed; the text says why. See [Alerts by mail](ALERTS.md#send-alerts-by-mail). Ends with the next mail or test that the mail server takes |
| This node lost N events | `events_lost` | They were dropped before the server confirmed them: from a full spool, or from the node's memory while its disk took no writes. Goes 7 days after the last loss the server heard of. An empty backlog or a restart of the node does not end it |
| This node's store was damaged and replaced | `spool_damaged` | See [Pi operations](PI-OPERATIONS.md#a-nodes-own-disk). Goes 7 days after the last one |
| Something seems to cover this camera, or it was turned to a view with little detail | `view_blocked` | Only with `view_checks = ["blocked"]` (experimental). If the camera was turned, check the privacy masks on the node first, then the zones; if the new view is right, switch the camera off and on (saving zones does not end this). Else clean the lens and remove what is in front of it. Thick fog looks the same and passes |
| This camera seems to look at another place than before | `view_moved` | Only with `view_checks = ["moved"]` (experimental). Check the privacy masks on the node first, then the zones. If the view is right, save the zones or switch the camera off and on |
| This node cannot write to its own disk | `node_storage` | From the node's latest report, so up to 5 minutes old. The node goes on, with new events in memory |

- `events_lost` can count too much: an event that arrived but whose confirmation was lost. It leaves out what was only in
  memory when the node lost power or was killed, what a damaged spool still held (that number is not known), and what was
  in a journal (`-wal`) that is damaged while the spool itself is not: SQLite passes over that without a word.
- The 7 days are corrected when the server's clock is set while core runs. If core was restarted between a loss and the
  correction, a loss noted by a clock that was behind can go early, and one noted by a clock that was ahead stays for 7
  days from the restart.
- The node keeps its totals in `<spool>.losses`. If that file is deleted or unreadable, the node counts from zero, and the
  server shows new losses only once they pass the old total. A count that cannot be written is tried again every 5 seconds.
- `SW_SPOOL_PATH`'s directory must let the edge create files: damaged spools are kept there, at most ten.
- Upgrade core before the edges: an older core rejects `node.status` with the new fields, and records each in its audit
  log. An older edge works with a newer core, and shows none of the three node rows.

## Limits
`SW_NODE_RATE` (default 50 messages/s per node, burst 5000, 0 = off) delays a node that sends faster;
nothing is lost. `SW_DB_WARN_MB` (default 2048) makes the dashboard and the core log warn when the
database holds more. The space that deletions freed is not counted, so lowering the retention clears the warning,
although the file keeps its size. `SW_DISK_WARN_MB` (default 1024, for core and the API) is the free space under which
both warn. Both limits are whole numbers of MB; core and the API do not start with anything else.

`SW_PUBLISH_WINDOW` (on the node; default 16, kept within 1 to 20) is how many events may be on their way to the
broker without its acknowledgement (ADR-0012). The node narrows the window by itself when acknowledgements stop
coming and widens it again afterwards. 1 sends one event at a time. The shipped compose files do not pass this
variable through: to change it, add it to the edge service's `environment` in a compose override file.

## Real sensors
Replace blocks in `infrastructure/docker/edge.toml`, grant the matching `devices:`, and build with
`--build-arg FLAVOUR=vision` for camera or SDR. No block has been run with hardware in a container; outside one, the radio, a USB webcam and
gpsd were tried briefly on a Pi (experimental, docs/HARDWARE.md). On a Pi set up with [the guide](INSTALL.md), edit
`~/.local/share/signalweave/<node>/edge.toml` instead and run `systemctl --user restart signalweave-edge-<node>`.

```toml
[[adapter]]
type = "gpsd"
id = "gps"
host = "172.17.0.1"        # gpsd on the host
position = false           # send no latitude and longitude, only fix, time quality and satellites; without this line they are sent

[[adapter]]
type = "camera"
id = "cam"                 # an id ending in "-cam" is taken for a camera before it says so itself
source = 0                 # or "/dev/video0", an rtsp:// URL, or a file
detector = "yolox"         # or "motion"
model = "/models/yolox_nano.onnx"      # scripts/fetch_model.py
# hit_period_s = 1                      # live: seconds one min_hits frame stands for; 0: count frames (files: 0)
# max_fps = 8                           # live sources only: detections a second at most (docs/HARDWARE.md)
# view_checks = ["frozen", "blocked", "moved"]  # live sources only (experimental, off by default; see below)
preview_path = "/data/preview.jpg"     # optional; also set SW_PREVIEW_PATH for the API (same host)
zones = [{ name = "driveway", polygon = [[0, 0.5], [1, 0.5], [1, 1], [0, 1]] }]
masks = [{ name = "neighbour", polygon = [[0, 0], [0.2, 0], [0.2, 1], [0, 1]] }]
# lines = [{ name = "gate", points = [[0.3, 0.6], [0.8, 0.6]] }]  # count in and out (experimental; see below)

[[adapter]]
type = "sdr"
id = "rf"
source = "soapy"
driver = "driver=bladerf"  # SoapySDR and its bladeRF module are system packages, not in the image
# driver_root = "/opt/radio"           # a SoapySDR installation of your own; its driver modules replace the system's

[[adapter]]
type = "presence"
id = "lan"
enrollments = "/data/enrollments.json" # python -m signalweave_adapter_env.presence enroll ...
```
### Devices you did not register (experimental)
The presence sensor can also record when something that is not enrolled was on the node's network, and how many at once, and the dashboard
shows where the node was then (ADR-0048). Tried with made-up tables only.

1. Enroll your own fixed equipment, or everything counts it: the router first, then printers, the server and the like, each with
   `python -m signalweave_adapter_env.presence enroll --ref router --own-equipment --consent "mine"`. They are recognised and never reported.
2. Add `report_unrecognized = true` to the `[[adapter]]` block of the presence sensor and restart the node.
3. For positions, the node's GPS has to send them (`position = true` in its block; off by default on new nodes) and have a fix. The store then
   holds where the node was.
4. Operators and admins (and an access token with the operator's view and single events, through the events) read it. It is on **Timeline**, under Unrecognized devices: a table of times, and a map of the node's positions with no streets
   (nothing is fetched from outside). The records are ordinary events: kept as long as standard data, deleted and exported with the rest, and
   in a handover bundle.

Above the table it says when the presence sensors were not reporting, also one that never sent an answer about unrecognized devices (it is named), and a time in the table ends where its sensor was not watching. A sensor is on record by a stored presence event or by its description of itself, which is kept for 7 days: one that has been silent longer and left no presence event drops off, as does its history once that expires. A sensor whose `report_unrecognized` was switched off after it had answered still counts as one that reports. That a sensor
reported does not show that it could see a device. The **Household presence** card on the Overview says "not known now" beside the last state while
the device's sensor is not reporting.

**What it misses.** The node only knows devices that have exchanged something with it: one that joined the network and never talked to the node
is not noticed, and the node does not go looking. A connected device that goes quiet (a sleeping phone) stops being counted within minutes, so
one visit can show as several times: a gap or a "To" does not show that it left. "To" is the last time a number was sent, at most 5 minutes
before the last sighting. A number that went down is also sent up to 5 minutes late. Devices that are only nearby, or on another network, are not seen at all, so a node that is
away from a network with others on it records nothing. It does not tell devices apart: two times are not known to be the same device. Phones
that use a new address count like any other.

**What else it counts.** Every interface of the node's computer: containers or virtual machines on a bridge, a second router, the gateway of a
phone's hotspot. Enroll such things as your own equipment. A person who withdraws consent loses their history, and from then on their device
counts as unregistered, with times and positions like any other: nothing is kept that could leave it out. Somebody who lives there should know
that before they withdraw.

### Timeline (experimental)
The Timeline tab (operators and admins) shows one period, 6 hours, 24 hours or 7 days, in 96 equal cells (ADR-0049):
whether a node with a GPS moved, the loudest reading of each radio band (shaded against that band only), the visits each
camera zone and line counted, and whether your registered devices were there. A hatched cell means that the camera was
not watching, that its view was dark, blocked or moved, or that this is not known; an empty one that nothing is known.
Neither means that nothing happened. A bar at the left edge of a camera's cell marks a change of the camera, a zone or a line, which is listed
below with any events a node lost (those have no time, so no cell is marked). "Standing" is shown only where a running receiver with a fix said so throughout, at least every 3
minutes. A device is "there" in a cell if it was there for any of it, "not there" only if that was known for all of it. A
device's state is shown only while its sensor ran without a break since the state was reported, so after a restart or a
fault the row is empty until it is reported again. Device reports are kept 7 days: one that has not changed for longer
is not shown. Two things in the same cell are not thereby connected: the page draws them side by side and judges
nothing. Tried with made-up data only.

### A node in a car (experimental)
The GPS can tell that the node moves, and the radio can use other settings then (ADR-0046). Tried with made-up data only:
not with a receiver on the road.

```toml
[[adapter]]
type = "gpsd"
id = "gps"
position = false
motion = true              # send `moving`: it says when the node travelled; needs no position
# moving_speed_mps = 2.5   # from this speed, held for moving_after_s (20), it moves
# still_speed_mps = 1.0    # below this speed, held for still_after_s (180), it stands

[[adapter]]
type = "sdr"
id = "rf"
source = "soapy"
bands = [{ name = "ism_915", center_hz = 915e6, sample_rate = 2e6 }]
mobile = { period_s = 10, bands = [{ name = "ism_433", center_hz = 433.92e6, sample_rate = 2e6 }] }   # also gain_db,
                                                        # which needs a gain_db for the usual bands, else it is ignored
```

Update the server before the node: an older server refuses events that carry `moving`. A short time without a fix
changes nothing; after `lost_after_s` (300) without one, as in a garage, a long tunnel or with a GPS that failed, the node stands again.
It also stands until it has had a fix, which after a cold start can take minutes: **readings from the start of a journey
go into the "louder than usual" comparison as if they were from home.** Marked readings are left out of it. Camera
counts are not changed. Only the built-in GPS and radio sensors take part, not plugin sensors.

### Sweep: search your car and belongings (experimental)
A signal strength meter per band (ADR-0047). It says how strong a band is, not what is sent or who sends it. Timed on one Pi 5
with a bladeRF (levels not checked). Not tried against any known transmitter or tracker.

**What it can miss.** The radio listens to one slice of one band at a time, for a few thousandths of a second, then
moves on. A pass over a country's bands takes about 10 seconds on a Pi 5 with a bladeRF, and each slice is heard for a
few thousandths of a second of it. Short bursts are nearly always missed, and longer transmissions can be too. A tracker that is silent or only
records does not show at all. **Finding nothing does not mean there is nothing.** If you find a device, follow
[If you find a tracker](ANTI-STALKING.md#if-you-find-a-tracker): do not drive home or anywhere secret with it.

**What you need.** A radio node installed with remote settings ([Settings pushed from the dashboard](#settings-pushed-from-the-dashboard)), and a fixed `gain_db` on
the radio: with automatic gain the level would not rise as you come closer. A radio with a fixed gain offers the scan
by itself; nothing else has to be prepared. Update the server before the node: an older server refuses `rf.sweep`.

**How to search.**
1. **The box must reach its server**: the readings are shown by the server, so away from its network you see nothing.
   Connect the node with a cable if you can: its own Wi-Fi sends during the sweep, and so does the phone or computer you
   read the page on. Keep both several metres from the antenna, and go where there are few other people.
2. Open Radio, pick the **country** you are in and press **Scan** (admins only; it asks for your password). **Stop
   scan** goes back to the radio's installed setting.
3. Wait until every band has a current reading, and press **This is quiet** away from what you search.
4. Move the antenna slowly around the car or bag, inside and underneath. Stay at each place for a minute or more.
   **Do not watch the page while driving.** Many trackers send only when they move; to search while moving, the server
   has to travel with the box and somebody else has to drive. The quiet reading then means little, as the surroundings
   change all the time.
5. A band that rises again and again when the antenna is near one spot is worth looking at by hand.

**What a country's scan listens on.** The bands on which phones send to public mobile networks, the short-range bands
near 433, 868 or 915 MHz, and 2.4 GHz (`packages/event-schema/signalweave_events/regions.py`). Countries are grouped
into a few regions, and a region may include a band one of its countries does not use. The list was collected on
2026-12-27, mostly from volunteer-kept tables: it may be incomplete or out of date. The wide time-shared mobile bands
(38, 40, 41, 42, 43, 48 and 5G n77 to n79) are left out. **Also not heard:** satellite uplinks (satellite trackers),
315 MHz and Japan's 426 MHz, 1.2, 5 and 5.8 GHz (video transmitters, Wi-Fi), ultra-wideband, the VHF and UHF of radio
microphones, and everything else outside the listed spans. A country that is not listed cannot be chosen. A host so
slow that a pass takes over 30 seconds shows bands as having no reading. To take the scan away from a radio, put
`scan = false` in its `[[adapter]]` block.

To search other bands, prepare a setting of your own, with `bands` in place of a country:

```toml
[[option]]
sensor = "rf"
name = "sweep"
type = "sdr"
source = "soapy"
driver = "driver=bladerf"
gain_db = 30
bands = [{ name = "ism_915", center_hz = 915e6, sample_rate = 2e6 }]     # measured all along, also during the sweep
sweep = { for_s = 1800, period_s = 1, gain_db = 30, bands = [
  { name = "low_433", center_hz = 433.92e6, sample_rate = 2e6 },
  { name = "mid_915", center_hz = 915e6, sample_rate = 8e6 },
] }
```

Each such band covers only about `sample_rate` hertz near `center_hz` (in a sweep from three eighths below to five
eighths above). `region = "US"` in place of `bands` gives a country's list. Start such a setting under Admin by its
name, and end it by choosing `installed`.

The scan ends by itself after `for_s` seconds (30 minutes, at most 2 hours). Press **Stop scan**, then **Scan** for
another. A node that restarts with a scan chosen scans again. The usual bands go on being measured during the sweep.

### Live cameras (experimental)

A live camera (device index, `/dev/` path or `rtsp://` URL) is detected and tracked on a thread of its own, at the
camera's rate and at most `max_fps` times a second (default 8; costs in docs/HARDWARE.md); each tick only collects the finished events, stamped
with the frame's time. Tracking matches boxes between consecutive detections, so a low `max_fps` misses people who
move fast (also since ADR-0036: the first two boxes of somebody must overlap), and a higher one costs CPU. `min_hits` frames must also span time: they once arrived a second apart, so a track is confirmed (and a zone
change accepted) only after `min_hits` sightings covering at least `(min_hits - 1) * hit_period_s` seconds
(default `hit_period_s = 1`, 90% of it allowed for timing jitter: about 1.8 s for `min_hits = 3`), whatever the
frame rate. That also means something in view for under that time is not reported, which at 8 fps is more than
the old three frames: lower `hit_period_s` to confirm sooner, or set it to 0 to count frames only. The background
model of `detector = "motion"` is timed the same way (forgets over 200 s, reports nothing for the first 10 s of
video), from the frames' timestamps. Video files are still processed one frame per tick and still count frames, whatever `tick_s` is (`hit_period_s`
defaults to 0 for them and the motion model is not timed). Stopping the
node, or switching a camera off from the dashboard, can wait up to 2.2 s per camera for a detection or a model load
to end. Experimental.

### Counting at a line (experimental)

A camera with `detector = "yolox"` can count who crosses a line, and which way (ADR-0038). Nothing is counted until somebody defines a line.
An admin draws one on the Overview: **Zones and lines**, **Edit zones and lines**, a name, **Add a line** (see the
[handbook](OPERATOR-HANDBOOK.md)). A camera that only sees motion, or a node that is too old for lines, says so there and is offered none.
`lines` in `edge.toml` does the same, and so does `POST /api/nodes/<node>/settings` with
`{"lines": {"porch": [{"name": "gate", "points": [[0.3, 0.6], [0.8, 0.6]]}]}}`. That replaces all lines of the camera; `[]` takes them away.
Without more, it replaces whatever is there, also what somebody drew a minute ago, or what a silent camera has that the server does not show. To be safe do as the editor does.
Read `GET /api/zones/drawn?node=<node>&sensor=porch` (operators): the camera's zones and lines, and in `stamps` a short stamp of each. Send the stamps along, one for each camera and
kind that you change: `"started_from": {"lines": {"porch": "<stamp>"}}`; if one is missing the answer is 422. The server answers 409 and sends nothing if the camera has something
else now, if it is not known what it has, or if somebody else's change of it has no answer yet. A kind without a stamp is in `unknown`, with the reason: `silent`, `uncertain`,
`waiting`, or `unsaid` (a node that says nothing of lines). The answer to your change has the stamps to go on with.
`GET /api/lines` (operators) shows what each camera reports, and `GET /api/lines/cameras` which cameras can have a line. Upgrade the server before
the nodes. A camera that can count at lines says so every hour, also with none (`sensor.lines` with the count 0). A server from before lines refuses that one event an hour for
each camera and writes it to its audit log; its counts and the watched time stay the same. That is why the server goes first: with 8 cameras these are 192 records a day, and the audit
log on the page shows 100 at a time, so other records are soon further back: **Older records**, or *changes of accounts* or *accounts and sign-ins* for those alone.
- **In** is towards your right hand if you go from the first point to the second in the picture. The line above, from left to right, counts "in" for
  who comes down the picture. Swap the points to swap in and out.
- 0 to 4 lines a camera, each at least 0.05 long, named like a zone and not like a zone of that camera. The feet have to go over the line itself, not past its ends.
- **Turning back counts as neither.** Someone counts once they were clearly on the other side for about 1.8 s, or were last seen there. The time is that of the step over the line.
- **Where to put it.** People need to be seen for about a second before the line and after it, so keep it away from the edge of the picture and from doors. Who is first seen
  just before the line, or passes the whole picture in under about 2 s, is mostly missed. Below about 5 pictures a second most are missed.
- **Keep it away from what is hidden.** Near a privacy mask or a masked zone the camera counts only who cannot be in it, and it can never tell whose feet are out of
  sight. So a line **above** such a place in the picture (nearer to the top) counts nobody if the place is as wide as the way. Beside or below the place it misses about half of
  those who come out of it or go into it, more of those who go in. Then "in" and "out" do not match. The node's log says once that a line is at such a place; the dashboard does not.
- **Not where people stand.** Several who stand about at the line and hide each other are told as passages again and again. So is who was last seen just beyond the line and
  went back unseen. A change of the lines, a stop or a fault loses who is on the way over.
- **Put the line where the feet are visible.** Legs that are out of sight for part of the way (a parked car, a hedge, a counter) give false passages. Somebody with a pushchair behind a hedge nearly always does.
- A line that goes up and down in the picture does better than a level one where people walk to and fro along it.
- Who turns, sits down or gets up just at the line may be missed. Who goes away and turns there may be told only when they leave the picture, with the right time. A stop, a fault or new lines before that lose it.
- A shadow is allowed for beside a hidden place. A strong reflection, or a box that shows one side of somebody at the edge, is not: it can still make a crossing of somebody who stayed in the hidden place.
- The Overview shows each line's passages of today, Activity those of 90 days and of each week, and the CSV report those of each day or week. `GET /api/summary` has them under `lines`, also by week (`by_week`, with `watched_by_week`; null: not known). The events are in History, and an alert rule can name a line.
  Viewers read 0, and not "not known", for the time before the line was drawn. Their weekly table leaves out a line's weeks before the first one with a passage; the API and the CSV report still say 0.
- **In minus out is not the number inside.** Every passage that was missed stays in that sum. SignalWeave does not show it.
- An older server refuses these events, and what it refused is lost. If you go back to one: delete rules for a line first, and `sensor.lines` events too, because the old server shows
  those to viewers.

All of this was tried with made-up boxes only. Do a count of your own at the line before you rely on it.

`view_checks` takes any of `"frozen"`, `"blocked"` and `"moved"`.

`"frozen"` reports a camera that sends the same picture, or the same up to 64 pictures, again and again.
**Experimental, and off by default** for every camera: nobody has measured yet that a real camera in light never sends a
picture twice. If yours does, the check would call good hours "not watched". Another word in the list is refused, and
that camera does not start; `[]` is no check.
- Once a second the node compares a checksum of the picture, with masks and masked zones blacked out, with the last 64.
  After 60 repeats in a row (about a minute; 300 for `rtsp://`, about five) the camera reports a fault. The dashboard
  lists "This camera keeps sending the same picture", and the time from the report on counts as not watched. The time
  before the report still reads as watched.
- Detection and counting go on, and nothing is lost. The camera is not opened again by itself.
- The fault ends after 5 new pictures in a row, and the time counts as watched again about two minutes later, or with the
  next event. Switching the camera off and on, or a restart, also starts the check anew.
- Never judged: a picture that is black, very dark, overexposed or without detail, and a video file. So a camera that
  freezes on a black picture is not found, and a fault that began in light can stay until there is light again.
- If the camera already reported another fault when the picture froze, the list goes on showing that one.

`"blocked"` and `"moved"` compare the picture with how it looked in the first ten minutes after the start (ADR-0035).
**Experimental, off by default, and tried with made-up pictures only.** They change no count and no "watched": they put a
note beside the figures, in the export (`coverage.note`), in the last column of the report and in the daily summary, and
an advisory under "Worth a look". No alert or message is sent. The advisory does count in Home Assistant's
`Needs attention`, as every advisory does.
- *Blocked:* most of the detail is gone for 10 minutes. A cover, dirt, thick fog and a van right in front of the lens look
  the same, and so does **a camera that was turned to the sky, a wall or another plain view**: then the masks come first (see
  below). A picture that is only out of focus is not noticed.
- *Too dark:* the picture is nearly black for 10 minutes. A lens cap and a night without a lamp look the same, so this is a
  note and no advisory. An unlit yard has it every night.
- *Moved:* the scene is shifted by 2 to 25% of the width for 10 minutes. *Looks different:* it matches nowhere for an hour,
  as when the camera was turned far away, or something large stands before it.
- **After a move the privacy masks may cover the wrong place, because they stay where they were in the picture.** Check them
  first. Masks and zones are never changed by themselves, and the preview goes on.
- If the new view is right, save the zones of the camera on the dashboard or switch it off and on there; without
  `--remote-settings`, restart the edge service. It then learns for ten minutes. Saving zones does this every time, also if
  the camera was moved without anybody knowing. While the camera is called blocked, saving zones does not end that:
  switch it off and on.
- **A restart, or switching the camera off and on, also ends "blocked", even if the camera is still covered or turned to the
  sky.** The note and the advisory go, and the camera may take what it sees then as right. So look at the camera first.
  Operators read under the figures when a view was taken as right after it had looked blocked or moved.
- The times are counted in looks, one a second at most. With under one picture a second ten minutes take longer (20 at one
  picture in 2 seconds).
- With only one of the two switched on, nothing is said of what the other would find. With only `"moved"`, a camera that is
  covered, or that was turned to a plain view, reads as not checked: no note and no advisory. So switch on both.
- A viewer, and a token without single events, reads the times of these notes by whole hours of the site's time zone. In a
  report for a time zone that differs from it by part of an hour, a note can therefore stand beside the next day (or the
  day before) as well.
- In an `[[option]]` block (a camera that can be chosen in the dashboard) `view_checks` belongs to that block alone: write it
  into each. Another choice begins anew: the new camera learns for ten minutes, and nothing that was said of the former
  one counts for it.
- After ten errors in a row the check begins anew and learns the view it finds.
- Not noticed: a move while the node or the camera was off, or just before a restart, because what the camera saw is kept
  in memory only. A restart takes the view it finds as the right one; operators read so under the figures.
- Not judged: masks and masked zones (with a border), a picture of which they leave less than about a third, a scene without
  detail, and a video file. A camera that turns by itself must have `"moved"` off.
- Upgrade the server first. An older one refuses these reports and notes it in its audit log; its counts stay right.

The presence adapter runs `ip -s neigh show` (package `iproute2`) against the host's neighbour table.
The image has no `iproute2`, so run it on bare metal (`infrastructure/systemd/`), or add the package and
host networking. Presence is judged by how recently the kernel confirmed the device; phones that sleep
deeply may show as away. Raise `away_after_s` (default 600) if they do.

Zone names (letters, digits, space, `_`, `-`, starting with a letter) and band names (lower case) are
checked at startup. When zones overlap, the first one listed wins, so list inner zones first. A camera
that cannot be reached is retried with a delay that grows to one minute.

## Back up, restore, upgrade and roll back a server

`scripts/server_upkeep.py` does each with one command, on a server that `signalweave_init.py` set up. **Tested only with
rootless podman on amd64** (`tests/server_upkeep_smoke.sh`, a simulated edge); not with Docker, on arm64 or on a Pi, and not with a
large database. It needs podman, podman-compose and the Python standard library. A server on PostgreSQL (experimental) is refused.
Every command takes `--dry-run`: it prints the steps and changes nothing. If the install uses another project name or
settings file, add `--project` and `--env-file`.

Exit status 0: done. 1: refused, failed or interrupted, and the server is as it was. 3: the server needs a person; the last lines say why
and name the next command. When the cause is gone, the same command can also simply be repeated: it finishes the job, or says which command does.
What it does after a failure follows from what it finds (which containers there are, their image, whether the database files are the ones from
before, the settings file), not from what a step reported.
Ctrl-C, SIGTERM or a lost SSH session at any moment ends in one of these three: a signal is acted on only between two commands, and never
cuts short a way back that has begun. "The server is as it was" is printed only after the containers and the settings file were compared
with those from before, and core and the dashboard are healthy again if they were. If more than one thing goes wrong, the last lines
name each of them, and a server that is not healthy after it was started again always means status 3. An edge or broker that ran in the same stack has to run again too; otherwise an upgrade goes back, and a restore or
rollback ends with status 3.

### Back up
1. `python3 scripts/server_upkeep.py backup --dry-run`, then the same without `--dry-run`.
2. Read the last lines: the directory, the number of events and accounts. `--to DIR` chooses another place than `./backups`.
3. If the backup runs on a schedule, read what it prints: `ATTENTION: … Line N of the settings file is not written plainly` is a warning, with status 0, but an
   upgrade will stop until that line is corrected. Status 1 means that no backup was made, 3 that the server needs attention.
4. Copy the directory to an encrypted place on another disk. Remove old ones on schedule: retention and deletion do not reach them.

Core and the dashboard stop while the files are copied (seconds for a small database); the broker keeps running, and the nodes keep
what core has not confirmed. After a kill or a full disk the journal of the database can end in the middle of an entry. If nothing shows
that this entry was never confirmed, no backup is made and the reason starts with `INCOMPLETE`: follow
[Database damaged](PI-OPERATIONS.md#database-damaged). The `-shm` file beside the database is what shows it, so never delete it. If a step fails, or you press Ctrl-C or lose the SSH session, the unfinished copy is removed and the
server started again. A step that stops or starts containers is finished first, so this can take until the server is healthy
(`--wait`, 180 seconds at most by default); press Ctrl-C once and wait for the prompt. If
the script itself is killed (`kill -9`, power loss) nothing starts the server again, unless [the helper](#after-a-host-reboot) is installed: use the command under "After a host reboot". The
directory that is left has no `backup.json`; `restore` refuses it and the next backup names it.

| In the backup | Not in it |
|---|---|
| events, audit log, settings, zones pushed from the dashboard (`core.db`) | sign-in sessions (everyone signs in again), API tokens (make new ones) |
| accounts, with the second steps at sign-in, hashes of the recovery codes and the rule (`auth.db`) | what waits in the broker (the nodes send it again) |
| all of `secrets/`: CA key, certificates, node passwords, command keys | the spool, `edge.toml` and masks of the nodes |
| `signalweave.env` | the images and the source tree (`backup.json` says which version it was, and without internet the last line which bundle you need) |

**It holds personal data and every key of the server**, those of the authenticator apps too. Directories are 0700 and files 0600; nothing is encrypted. An existing
backup is never written over.

### Restore
A restore goes into a project, secrets directory and settings file that do not exist yet. It never writes over one.

1. On the machine for the server, get the source tree of the version that made the backup, or a newer one. An older one refuses the
   database if its schema is too new.
2. If the old server still runs, stop it: `podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile full down`
   (without `-v`, which would delete the data). `--profile full` also stops an edge in the same stack; with `server` it would run on. That
   there is no container of an edge is no harm. If you run the monitoring, add `--profile monitoring`. `-p` is the project name: `signalweave`, or what you gave with `--project`. Without it
   compose takes the name of the directory, and in a checkout with another name the old server keeps running and confirming events.
   Check with `podman ps` that its containers are gone.
3. On a new machine:
   `python3 scripts/server_upkeep.py restore <backup>`. Beside an existing install add `--project second --env-file second.env
   --secrets second-secrets`. If the address or the ports differ, add `--bind <address>`, `--mqtt-port`, `--api-port`. The image that made
   the backup is used if it is there, also if its name was given to another one since; otherwise one is built from the source tree.
   Without internet: `--bundle DIR` ([how](INSTALL.md#restore-from-a-bundle), experimental). It takes both images from there, and the backup's schema and version are compared before anything is made.
   **The secrets directory holds every key of the server.** Inside the source tree, end its name in `-secrets`, that of the settings file in
   `.env`, and that of a directory for backups (`--to`) in `-backups`: git ignores those names. With any other name `git add -A` would commit the keys.
   A path in the settings file that lay in the old secrets directory, such as `SW_COMMAND_KEY`, points into the new one afterwards. Any other
   path is kept, and the output names it. The backup records which they are. Paths are read as compose reads them (`~`, or below the source tree);
   a link is not followed, so a path that reaches the directory through one counts as another path.
4. Sign in, open the audit log, and check that the nodes report. They need no new enrolment **if they reach the server under the same
   name or address and port**. If the address is new, make certificates for it (`signalweave_init.py --reissue-certs --host <name or address>`,
   with the same `--project`, `--env-file` and `--secrets`) and change the address on each node. This keeps the ports and the other lines
   of the settings file; an address that was chosen stays while this machine has it: the one you gave
   the restore with `--bind`, or without that the one the old server was given with `--bind` (`SW_BIND_CHOSEN` in the settings file). Otherwise
   the broker and the dashboard then listen on the address towards the default route, or without a route on the one in the settings file.
5. Deletions, consent withdrawals, retention and account changes made after the backup are **not** known to the restored server, and the
   nodes start to report at once (a node says its consent withdrawals again at each start, so restarting the nodes repeats
   those). Repeat them now: [After a restore](PI-OPERATIONS.md#after-a-restore) has the command that lists them
   from the replaced database. To repeat them before any node can connect, restore with `--no-start` and keep the broker's
   port closed in the firewall until it is done (`SW_MQTT_PORT` in the settings file, 8883 if it is not there;
   `unset SW_MQTT_PORT` before you type a compose command, because a variable of the shell wins over the file). An edge in the same stack does not go through that port: start with `--profile server` instead of
   `full` until then.

**Second steps** are those of the backup. Recovery codes that were used since are good again: everybody makes new ones (**Your sign-in**). Who changed the phone since needs a code of
the old one, or [Lost phone](#lost-phone). A backup from before a second step was turned on has none: the password alone signs in, until it is turned on again.

If a restore is interrupted, or the server does not get healthy, after the data was put in place, it ends with status 3. The restored
volume, secrets and settings file stay; the output names them and gives the commands to start or to remove them. Before that point
everything this run made is removed. The settings file is written last, so as long as there is none, the data is not complete.

Events that core confirmed after the backup are lost: the nodes no longer have them. For a planned move, stop the server
first (step 2 with `stop` instead of `down`, the same `-p`), check with `podman ps` that core has stopped, and then make the backup, which
leaves a stopped server stopped. Nothing is confirmed after it, so nothing is lost.

### Upgrade and roll back
`signalweave_init.py` builds an image only if there is none, so running it after a source update keeps the old code. It says so.

Upgrade the server before the nodes ([then each Pi](INSTALL.md#update)): an older core refuses what a newer node may send, such
as lines, `moving`, sweeps, or the settings of a camera or radio.

1. Update the source tree (`git pull` or a checkout of the version). Do not run `podman-compose build`.
2. `python3 scripts/server_upkeep.py upgrade --dry-run`, then without `--dry-run`. It builds `signalweave:<version>-<commit>` while the
   server runs, stops core and the dashboard, makes a backup as above, adds missing secret files and broker rules (yours stay), writes `SW_IMAGE` to
   `signalweave.env`, starts the new image and waits (`--wait`, 180 seconds) until core and the dashboard are healthy **and** the
   running dashboard service reports the new version. The first start after a schema change can take longer on a large database.
3. Check the version on the dashboard (Admin, Storage, "Software version") and that the nodes report.
4. Later, remove images you no longer need with `podman rmi signalweave:<old>`. Nothing is removed for you.

**Without internet** (experimental): `upgrade --bundle DIR` ([how](INSTALL.md#update-from-a-bundle)). It builds nothing, changes the broker too, and puts both images back if it
fails. `rollback` to a backup from before such an upgrade does the same; without a bundle the broker stays as it is.

**From how old a version?** The snapshot tool reads databases made by e209080 (2026-12-20) and later. If an older one is refused
(`requires a current, fully initialized core`), nothing is changed and the old version is started again. There is no tested way to
upgrade from such a version.

Always start the stack with `--env-file signalweave.env` from then on: without it compose uses `signalweave:local`, the old code.
`signalweave_init.py` and `server_upkeep.py` go by the settings file alone. A setting (`SW_...`) in the shell or in a file `.env` is not used,
and they name it. When you type a compose command yourself, a variable of the shell wins over the file: `unset` it first.

An image named after a version is used only if it says itself that it is that version, also with `--image`; one that does not is built anew
(without `--image`, and without podman's cache). If the upgrade fails before the new version was started, for example because the disk is
full, the containers that ran are started again and it ends with status 1.

**If the new version is not healthy** the command goes back to the image that ran before by itself and ends with status 1. By then core
of the new version may have confirmed events, and the nodes have erased them. **None of these is dropped:**

- If the old version can use the database as it is, the database stays. Nothing is replaced.
- If its own check refuses the database (a newer schema, or damage), the backup from before the switch takes its place, and each event that is only in the
  replaced database goes through the old version's ingest with its first receipt time. How long data is kept is carried over where the
  replaced database kept it for longer, because core deletes by that setting as soon as it starts; if that setting cannot be read, the
  command says so. Nothing else that was changed on the dashboard in between is carried over, a shorter retention included; deletions,
  consent and retention changes are listed so that you can repeat them. If the old core refuses an event, the
  command says how many. The replaced database stays in the backup directory (`replaced-<time>/`), with the logs of the new version.
- If the check cannot be made (podman does not start the container, no answer in time, a full disk), that says nothing about the database. It is left as
  it is, core and the dashboard stay stopped, and the command ends with status 3. Mend the cause and run the `rollback` command that it prints.

A failed upgrade also puts back every settings and secret file that it changed, unless somebody changed the file since.

**To go back later**, after an upgrade that looked good: `python3 scripts/server_upkeep.py rollback <backup>` with the backup that the
upgrade made (it printed the command). It works the same way. Before a schema change this keeps everything; after one, the settings
and pushed zones are those of the backup, and accounts stay as they are. Whether an edge is started with it follows the containers that
are there; if the stack was taken down (`down`, without `-v`), it follows the backup.

**A version from before the second step at sign-in does not know it: while it runs, the password alone signs in.** The command says so and names how many accounts have one.
Nothing of it is lost. After the next upgrade it is on again, and sessions made in between without it end. If the accounts too are replaced by the backup's, it is as after a restore.

**A version from before accounts could be limited to places does not let those in**, because it would show them everything. The command says how many there are. They can sign in again after the next upgrade.

**A version from before passwords could be given in the dashboard does not ask for them to be replaced.** The command says how many accounts still wait for a password of their own. While it runs, the admin who gave one can sign in with it, and a way back asked for in the dashboard is refused. Accounts that `only-admin` shut out are counted too, and stay shut.

It checks for free space at the backup before it stops anything: it keeps what it replaces there. If it fails before it has changed
data, it starts the version that ran again and ends with status 1. The two databases are replaced together or not at all. It reports success only when core and the dashboard are healthy **and**
run the image it went back to; otherwise it ends with status 3. Ctrl-C does not stop a rollback once it has begun to stop the server.

**After going back to a version without prepared sensors** (3ed3fdc and earlier; "What a sensor is" in Admin):
- Do not revert, or send, zones of a sensor for which something else than `installed` was chosen. The old server does not know the choice. A
  node of the new version refuses such zones ("Refused by the node"); so change them after the upgrade, or choose `installed` before you go back.
  Zones that the new server had sent for such a sensor cannot be reverted there: the old server answers 200 and sends them, and only the
  new node refuses them. A node that went back too runs what is installed, and would take the zones of the other camera.
- Revert of a choice answers with an error (500) and changes nothing.
- If the attention list had the item "switched off by the node itself" (`state_unreadable`), that list answers with an error (500) for about 10
  minutes, and alerts of the system wait for that time. Then the old core has removed the item. Such a sensor is still off: switch it on.
- A node that goes back too forgets all its saved zones if more than 8 cameras have some, and which sensors are off if there are more than 16: the old version reads each
  as one command, which may not name more. It then has the zones of `edge.toml`, and **starts those sensors**. Look at both afterwards.
- A change that waits because an "off" went ahead of it can be refused after either side went back ("Refused"). Send it again.
- A choice that still waits is sent by the old server too, and a node of the new version carries it out. Wait for its answer before you go back.

**Schema version.** Core's database says which schema it has (ADR-0026). Older code refuses a newer one with one message and
changes nothing: core and the dashboard then restart again and again with that message in `podman logs`. Use `rollback`, or start the
newer version. Code from before the marker (2026-12-22 and earlier) does not know it and would open such a database.

### After a host reboot
**The stack does not start by itself** with rootless podman. Its containers have the restart policy `unless-stopped`, which podman
applies only while it is running; the unit that podman ships for boot, `podman-restart.service`, starts only containers with the
policy `always` (checked in podman 5.7.0's unit file and with the same filter; the reboot itself was not tried).

1. Sign in as the user who owns the containers.
2. `podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile server up -d --no-build` in the source tree (or run
   `python3 scripts/signalweave_init.py` again). With an edge in the same stack write
   `--profile full`, or the edge stays off. Give your own name after `-p` if the install has another. Do not leave it out: in a
   directory that is not called `signalweave` compose would make a second, empty server. After going back from an upgrade from a
   bundle use `signalweave_init.py`, not compose: the source tree can name a broker that is not here. The script says so, with the
   `git checkout` to do first; compose would try to download it.
3. `podman ps`: the broker, core and the API are `healthy` within about a minute. The nodes send what they kept.

**To have it done at boot** (experimental, ADR-0043; tried with real podman and systemd in a container, not with the reboot of a real computer): `python3 scripts/server_helper.py install`, as the user who
owns the containers, with `--project` and `--env-file` if the install has others. It writes the user unit
`signalweave-server-<project>.service` and starts it. The user also needs linger, or nothing starts before it signs in and its containers end when it signs out:
`sudo loginctl enable-linger <user>`, which `install` prints and does not run.

- After a start of the machine it runs `podman start` for the containers that ran before, and tries again for an hour, then once an hour. It makes no container and downloads nothing. It does not use the
  source tree for this, so the step with `git checkout` above is not needed.
- What somebody stopped for more than a minute stays off until it has run again. A stop just before the reboot can be missed.
- If a `backup` was cut off, or an `upgrade` before it changed anything, it starts the server as it was. After that it looks whether the new version had stored anything (an event, a sign-in, a change):
  if not, it goes back to the version before; if it had, its data stays, and the new version is started again if it is healthy, or the version before if that can use the data. It does not matter how long the machine was off.
- What it cannot decide is left to you: the folder or the settings were changed meanwhile, three tries failed, or only the snapshot would help and there is newer data. It then starts what is there if that is one
  whole version. `status` and the log name the commands: `rollback` to go back, or `server_helper.py install` if the server is in order as it runs.
- If a way back replaced the data, `helper.log` lists what was done since the backup and has to be repeated.
- If you take a container away for good, such as the edge, run `install` once more. Until then the dashboard offers no switch.
- `podman-compose run` leaves a container with the name `<project>_<service>_tmp...`. The helper does not count or start it.
- `status` says what it would start and whether linger is on; exit status 1 if something is missing. `remove` takes the unit away; the server runs on.
- Its notes and `helper.log` are in `~/.local/state/signalweave/<project>/`. `journalctl --user -u signalweave-server-<project>` has the same lines.
- If you made the unit `signalweave-server.service` from an older version of this page, switch it off: `systemctl --user disable signalweave-server.service`. `install` tells you if it is there.
- A `git checkout` of a version without `scripts/server_helper.py` leaves the unit without its program: `remove` it before.

With `install --updates` an admin can also ask for a backup, for the version that `server_upkeep.py prepare` made ready, and for the way back, in the dashboard
([how](INSTALL.md#update-the-server-from-the-dashboard)). One backup in 12 hours, one upgrade or way back in an hour, and 2 GiB have to stay free. A request that the helper
does not take up within ten minutes lapses. The card on Admin says why something was refused; the log on the server has the output of the command.
The API behind it, for admins and not for tokens: `GET /api/server` and `POST /api/server/requests` with `action`, `target` and `password`, and `code` for an
account with a second step.

## Ubuntu hosts: AppArmor confines the containerised broker
Ubuntu ships a profile attached to `/usr/sbin/mosquitto`, and it also applies inside rootless
containers:
1. Config outside `/etc/mosquitto/` is unreadable. Handled: the compose files mount it there.
2. The container runtime cannot signal the broker, so `stop`/`down` hang and leave it running. A
   host admin can allow it (this relaxes a host security profile) by adding to
   `/etc/apparmor.d/local/mosquitto`:

```
signal (receive) peer=crun,
signal (receive) peer=podman,
```
then `sudo apparmor_parser -r /etc/apparmor.d/mosquitto`. With this on one Ubuntu host, stop works.

## Not done
Disk encryption, log rotation, chrony setup, image signing, automatic certificate rotation,
resource limits (set them after measuring real workloads).

## Privacy controls (experimental)

The Overview shows "What this install stores" to every signed-in role: retention days per category, whether identifiers
are stored, and when each consent ends. Admins get "Privacy controls" on the Admin tab (ADR-0022):

- *Retention level* `minimal`, `standard` or `extended` sets the days table; it applies at the next sweep and never brings
  back what was already deleted.
- *Retention level.* Choosing a level that keeps data for less time first shows how many stored events the next sweep
  would delete, and asks you to confirm; the change and its audit record are one commit. A longer level asks nothing.
  The days set one by one under "How long data is kept, in days" follow the same rule.
- *Consent deadlines* of 30, 90 or 365 days per sensor. After the deadline core queues a settings command that turns the
  sensor off (it needs the node to have settings pushes on). Renewing sets a new deadline and does not turn the sensor back
  on; use the adapter switch for that. Renewing (or clearing a deadline) also cancels a stop that was still waiting.
  Meanwhile core itself refuses to store anything new from that sensor after the deadline, even if the node never
  applies the stop (health and status records are still kept; what a camera says of its view is not). On a new install the first grant may ask you to try
  again in a minute: the consent clock needs two readings.
- *Forget* deletes events for a time range, a sensor or a zone. Press Count first (nothing is changed or logged), then
  Forget; the deletion is refused if the count changed in between and is recorded in the audit log as `privacy.forgotten`.
  Backups made earlier still hold the data. What a camera said of its own view names no zone: Forget for a zone keeps it, and
  says so; forget the time or the camera to delete it.

## Certificate expiry

The dashboard warns ("Worth a look") 30 days before the CA, dashboard or broker certificate ends. The dashboard and
broker certificates last 825 days: `python3 scripts/signalweave_init.py --reissue-certs` replaces them and keeps the CA.
The new ones keep the names of `SW_HOSTNAME` and of the old certificates, so no `--host` has to be repeated. Only the
address the server listened on and no longer has is left out; `--drop-host NAME` leaves out another. The command lists
what is no longer covered.
The CA lasts 1825 days and nothing renews it: a new CA means a new secrets directory's `ca.crt` on every node and in
every browser that trusts it. Plan it before the warning.

## Looking after nodes

- **Forget** (Admin, Nodes table): hides an offline node until it sends anything again. Events are kept. Its broker
  login still works; to revoke it run `python3 scripts/init_secrets.py secrets --revoke <node>` and restart the broker.
  A forgotten camera's history is kept, so the days it was down before being forgotten still count as incomplete;
  the days after do not. Forget is refused while core is putting off or refusing the node's messages for its clock,
  its rate or its consent. A node whose messages are refused for another reason (a bad label, for one) can still be
  forgotten, and its next message brings it back, so it may come and go from the list.
- **What can I see**: what core has on record about a node. It cannot see the node or the network.
- **Sensors, last 24 hours** (Overview): by when core received, so a backlog delivered late shows the outage as silent.
  A cell is silent when core heard nothing from that sensor itself (each working sensor sends a heartbeat every 5
  minutes); a failure stays shown while the node is heard, because an edge reports it once.
