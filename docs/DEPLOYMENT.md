# Deployment

## Profiles

| File / profile | Contents | Verified |
|---|---|---|
| `docker-compose.yml` `sim` | plaintext broker, core, simulated edge (development only) | rootless podman, amd64 |
| `compose.secure.yml` `full` | TLS broker, core, API + dashboard, edge | rootless podman, amd64 |
| `compose.secure.yml` `server` | broker, core, API (edges connect from elsewhere) | `compose_profiles_smoke.sh`: separate stacks on **one** host |
| `compose.secure.yml` `edge` | edge node only (the Pi) | same; buffers until the server is reachable. Not across a real LAN |
| `compose.secure.yml` `monitoring` | Prometheus scraping `/metrics` | same: scrapes over TLS |
| `compose.secure.yml` `lab` | isolated lab container | runs; loopback only |

Docker and the arm64 image build are untried.

## Single host

```bash
python3 scripts/init_secrets.py secrets --node node-a
podman-compose -f compose.secure.yml --profile full up -d --build
podman exec -it signalweave_api_1 python -m signalweave_api.users add admin --role admin   # name may differ: `podman ps`
```
Open `https://localhost:8443` and trust `secrets/ca.crt`. Ports bind 127.0.0.1 unless
`SW_API_BIND` / `SW_MQTT_BIND` say otherwise.

## Server plus Pi
1. Server: `init_secrets.py secrets --node porch --host server.lan`, then `SW_MQTT_BIND=<LAN IP>
   SW_API_BIND=<LAN IP> SW_HOSTNAME=server.lan ... --profile server up -d`.
2. Pi: copy `secrets/ca.crt` and `secrets/porch.password` (only these) into `./secrets/`, then
   `SW_NODE_ID=porch SW_MQTT_HOST=server.lan ... --profile edge up -d`. To let the dashboard change this node's
   settings, also copy `secrets/commands/porch.key` and add `SW_COMMAND_KEY=./secrets/porch.command.key`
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
number. Upgrading changes the simulated sensors' event ids once, so a simulated node restarted right after the
upgrade stores the current simulated day a second time.

## First run on simulated sensors
A new edge node can start with every sensor simulated, so the dashboard shows data within minutes, and then move to
real sensors one at a time. Nothing here needs hardware, and the long soak test is optional.
```bash
python -m signalweave_edge.firstrun init --config ~/sw-edge/edge.toml --node-id node-pi   # all sensors simulated
python -m signalweave_edge.firstrun status --config ~/sw-edge/edge.toml                  # what is simulated, what is real
```
(Run it with the same `PYTHONPATH` as the node, see "Edge" below. `init` refuses to overwrite a file without
`--force`, and keeps the old one as `edge.toml.bak`.) The file it writes has the four simulated sensors of the shipped
`infrastructure/docker/edge.toml`, with `visits_per_day = 1000` on the simulated camera so that an arrival shows a few
minutes after midnight UTC rather than about 06:00. Start the node as usual; a fresh server needs nothing else.

What you see: every simulated event carries `provenance.synthetic = true`. The dashboard shows a **SIMULATED** badge
beside simulated sensors, events, adapters, nodes, radio and chart data, and a banner that cannot be dismissed,
"Showing simulated data: enable your real sensors", with the next step, for as long as a sensor that reported in
the last 15 minutes is simulated. With no data at all the banner says so and names `init`. Silent sensors are not
counted, so the banner goes away once the simulated ones are switched or stopped.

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
gpsd works shows when the node starts, in its log and in Admin, Adapters. `camera` starts with `detector = "motion"`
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

## Pi edge quick start (experimental)
**Status: experimental.** `scripts/pi_quickstart.py` ran once against a Pi 5 and passed its six checks
(2026-12-14, research/HARDWARE-BENCHMARKS.md). The **steps by hand below have not been run as written**. In that run
`python3-soapysdr` was not installed: its files were unpacked into the home directory
(`apt-get download python3-soapysdr && dpkg -x`) and passed with `--pi-pythonpath`; the `~/sw-venv` already existed. A server on
a Linux workstation, one edge node on a Raspberry Pi 5 with a bladeRF 2.0 micro (receive only, one 2 MSPS band at
915 MHz) and simulated GPS, camera and weather sensors. No camera device is opened unless you ask: `--camera /dev/video0
--camera-model <model on the Pi>` adds the real webcam as `node-pi-webcam` beside the simulated camera (which stays,
so that the dashboard check has arrivals), with no preview. Check 3 then also needs the webcam to report without a
fault. The Pi's Python needs OpenCV and onnxruntime for this: `--pi-pythonpath` takes several directories separated by
colons. The option has unit tests and a dry run only; no full run has used it.

The scripted way does everything below, checks the result, and removes the server stack, keys and edge again:
```bash
python3 scripts/pi_quickstart.py --host <user>@<pi> --dry-run   # prints every command, runs none
python3 scripts/pi_quickstart.py --host <user>@<pi>             # about 45 min; evidence in research/overnight/
```
It uses ports 28301 and 28311, the compose project `sw-int-srv` and an image of its own
(`localhost/signalweave:sw-int`, which stays afterwards). Files it overwrites under `~/signalweave` on the Pi are kept
in `~/signalweave.before-<stamp>`. The steps by hand, which leave a running
system on the default ports, follow.

### Once, with sudo
On the Pi (Raspberry Pi OS Lite 64-bit, key login set up with `ssh-copy-id`):
```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip bladerf libbladerf-dev soapysdr-module-bladerf \
  soapysdr-tools python3-soapysdr python3-numpy rsync
```
The workstation needs podman, podman-compose, openssl and rsync.

### Once, without sudo
On the Pi:
```bash
python3 -m venv --system-site-packages ~/sw-venv      # system site packages: SoapySDR comes from apt
~/sw-venv/bin/pip install "jsonschema>=4.20" "paho-mqtt>=2.0"
~/sw-venv/bin/python -c "import numpy, SoapySDR; print(SoapySDR.Device.enumerate('driver=bladerf'))"
```
The last line must list the radio. libbladeRF loads the FPGA image for your board from `~/.config/Nuand/bladeRF/`.
If an existing `~/sw-venv` cannot import `SoapySDR`, recreate it as above. Without a working radio, use
`type = "sim-sdr"` below (the script: `--sdr sim`).

### 1. Server (workstation, in the repository)
`LAN` is the workstation's address as the Pi reaches it; open port 8883 to the Pi if a firewall is on.
```bash
export LAN=192.168.x.y
python3 scripts/init_secrets.py secrets --node node-pi --host $LAN
SW_MQTT_BIND=$LAN podman-compose -f compose.secure.yml --profile server up -d --build
podman exec -it signalweave_api_1 python -m signalweave_api.users add admin --role admin   # name: `podman ps`
```
The dashboard is `https://localhost:8443`; trust `secrets/ca.crt`.

### 2. Code and keys (workstation)
```bash
export PI=<user>@<pi>
# tracked files only; anything overwritten is kept in ~/signalweave.before
git ls-files -z | rsync -a --backup --backup-dir=../signalweave.before --from0 --files-from=- ./ $PI:signalweave/
ssh $PI 'mkdir -p -m 700 ~/sw-edge/secrets'
scp secrets/ca.crt secrets/node-pi.password $PI:sw-edge/secrets/
scp secrets/commands/node-pi.key $PI:sw-edge/secrets/
ssh $PI 'chmod 600 ~/sw-edge/secrets/*'
```
Copy only these three secrets. The key lets the dashboard change this node's settings; leave it out to refuse that.

### 3. Edge (on the Pi)
```bash
cat > ~/sw-edge/edge.toml <<'EOF'
[node]
id = "node-pi"
clock = "real"
tick_s = 1.0

[privacy]
profile = "production"

[[adapter]]
type = "sdr"
id = "sdr"
source = "soapy"
driver = "driver=bladerf"
period_s = 60
bands = [{ name = "ism_915", center_hz = 915e6, sample_rate = 2e6 }]

[[adapter]]
type = "sim-gps"
id = "gps"

[[adapter]]
type = "sim-vision"
id = "cam"
visits_per_day = 1000      # simulated traffic from just after midnight UTC, not only from about 06:00

[[adapter]]
type = "sim-weather"
id = "wx"
EOF
cd ~/signalweave
S=$HOME/sw-edge
export PYTHONPATH=packages/event-schema:packages/plugin-sdk:packages/analytics:apps/edge:adapters/gps:adapters/sdr:adapters/vision:adapters/environment:simulations
export SW_NODE_ID=node-pi SW_MQTT_HOST=192.168.x.y SW_MQTT_PORT=8883 SW_MQTT_USER=node-pi
export SW_MQTT_CAFILE=$S/secrets/ca.crt SW_MQTT_PASSWORD_FILE=$S/secrets/node-pi.password
export SW_COMMAND_KEY_FILE=$S/secrets/node-pi.key SW_REMOTE_STATE=$S/remote.json SW_SPOOL_PATH=$S/spool.db
nohup ~/sw-venv/bin/python -m signalweave_edge.main $S/edge.toml >> $S/edge.log 2>&1 &
echo $! > $S/edge.pid
```
This does not start again after a reboot; `infrastructure/systemd/` is the place to begin if it should.

### 4. Look
On the dashboard: Radio shows `ism_915` (levels are relative to the ADC full scale, flagged `uncalibrated`), and
Admin shows `node-pi` under Nodes and its adapters, which an admin can switch off and on. If nothing arrives, read
`~/sw-edge/edge.log` (see "When a node does not report").

### Stop
On the Pi: `kill "$(cat ~/sw-edge/edge.pid)"`. On the server: `podman-compose -f compose.secure.yml --profile
server down` (`down -v` also deletes the stored data).

## Settings pushed from the dashboard
An admin can switch adapters on and off and redraw camera zones from the dashboard (ADR-0010). Each change is
a command signed with a per-node key (`secrets/commands/<node>.key`, made by `scripts/init_secrets.py`),
sent through the broker, applied by the node and confirmed back; it shows under Admin, "Settings sent to
nodes". A command that is not answered within an hour expires.
- **Upgrading an existing deployment:** run `scripts/init_secrets.py secrets` again on the server (it only adds
  the new keys and ACL lines), then restart the broker and recreate core and the API. Core now mounts
  `secrets/commands`, so it will not start until that directory exists.
- **Turn it on for a node:** copy `secrets/commands/<node>.key` to that node and start it with
  `SW_COMMAND_KEY=<path to that file>`. Without it the node takes no settings from the server, which is the
  default. A single-host stack: `SW_COMMAND_KEY=./secrets/commands/node-a.key`.
- **Turn it off for a node:** start it without `SW_COMMAND_KEY`. It then ignores every command. To cut a node
  off for good, revoke it with `--revoke`.
- **Reset a key:** delete `secrets/commands/<node>.key`, run `init_secrets.py`, restart core and copy the new
  key to the node.
- The node keeps what it was told in `/data/remote.json` (its `edge-data` volume) and applies it again after a
  restart. Delete that file on the node to go back to what `edge.toml` says.
- Not changeable from the dashboard: adding adapters, sources and device paths, camera privacy masks,
  `masked_zones`, the profile, retention and credentials. Edit `edge.toml` on the node for those.

## Home Assistant
Start core with `SW_HOMEASSISTANT=1`. In Home Assistant add the MQTT integration: broker = the server,
port 8883, user `homeassistant`, password from `secrets/homeassistant.password`, and under advanced
settings a custom CA certificate, `secrets/ca.crt`. Checked once against Home Assistant 2026.12.2 on
the same container network: counts and a presence entity appeared, updated, and the presence entity
was removed on withdrawal.

The states count real events only: simulated visits and simulated sensors never drive them. The "Data source"
entity says what the last two days hold (`real`, `simulated only`, `mixed` or `none`), so zeros on a simulated-only
first run are not read as a quiet street.

## When a node does not report
- The edge log (`journalctl -u signalweave-edge`, or `podman logs`) says why it cannot use the broker, once, and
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

## Limits
`SW_NODE_RATE` (default 50 messages/s per node, burst 5000, 0 = off) delays a node that sends faster;
nothing is lost. `SW_DB_WARN_MB` (default 2048) makes the dashboard and the core log warn when the
database is larger.

`SW_PUBLISH_WINDOW` (on the node; default 16, kept within 1 to 20) is how many events may be on their way to the
broker without its acknowledgement (ADR-0012). The node narrows the window by itself when acknowledgements stop
coming and widens it again afterwards. 1 sends one event at a time. The shipped compose files do not pass this
variable through: to change it, add it to the edge service's `environment` in a compose override file.

## Real sensors
Replace blocks in `infrastructure/docker/edge.toml`, grant the matching `devices:`, and build with
`--build-arg FLAVOUR=vision` for camera or SDR. None of these blocks has
been run with hardware in a container; outside one, the SDR `soapy` source was tried briefly on a Pi with one
bladeRF (experimental, docs/HARDWARE.md).

```toml
[[adapter]]
type = "gpsd"
id = "gps"
host = "172.17.0.1"        # gpsd on the host

[[adapter]]
type = "camera"
id = "cam"                 # ids ending "-cam" are used to judge data completeness
source = 0                 # or "/dev/video0", an rtsp:// URL, or a file
detector = "yolox"         # or "motion"
model = "/models/yolox_nano.onnx"      # scripts/fetch_model.py
# hit_period_s = 1                      # live: seconds one min_hits frame stands for; 0: count frames (files: 0)
# max_fps = 8                           # live sources only: detections a second at most (docs/HARDWARE.md)
preview_path = "/data/preview.jpg"     # optional; also set SW_PREVIEW_PATH for the API (same host)
zones = [{ name = "driveway", polygon = [[0, 0.5], [1, 0.5], [1, 1], [0, 1]] }]
masks = [{ name = "neighbour", polygon = [[0, 0], [0.2, 0], [0.2, 1], [0, 1]] }]

[[adapter]]
type = "sdr"
id = "rf"
source = "soapy"
driver = "driver=bladerf"  # SoapySDR and its bladeRF module are system packages, not in the image

[[adapter]]
type = "presence"
id = "lan"
enrollments = "/data/enrollments.json" # python -m signalweave_adapter_env.presence enroll ...
```
A live camera (device index, `/dev/` path or `rtsp://` URL) is detected and tracked on a thread of its own, at the
camera's rate and at most `max_fps` times a second (default 8; costs in docs/HARDWARE.md); each tick only collects the finished events, stamped
with the frame's time. Tracking matches boxes between consecutive detections, so a low `max_fps` misses people who
move fast, and a higher one costs CPU. `min_hits` frames must also span time: they once arrived a second apart, so a track is confirmed (and a zone
change accepted) only after `min_hits` sightings covering at least `(min_hits - 1) * hit_period_s` seconds
(default `hit_period_s = 1`, 90% of it allowed for timing jitter: about 1.8 s for `min_hits = 3`), whatever the
frame rate. That also means something in view for under that time is not reported, which at 8 fps is more than
the old three frames: lower `hit_period_s` to confirm sooner, or set it to 0 to count frames only. The background
model of `detector = "motion"` is timed the same way (forgets over 200 s, reports nothing for the first 10 s of
video), from the frames' timestamps. Video files are still processed one frame per tick and still count frames, whatever `tick_s` is (`hit_period_s`
defaults to 0 for them and the motion model is not timed). Stopping the
node, or switching a camera off from the dashboard, can wait up to 2.2 s per camera for a detection or a model load
to end. Experimental.

The presence adapter runs `ip -s neigh show` (package `iproute2`) against the host's neighbour table.
The image has no `iproute2`, so run it on bare metal (`infrastructure/systemd/`), or add the package and
host networking. Presence is judged by how recently the kernel confirmed the device; phones that sleep
deeply may show as away. Raise `away_after_s` (default 600) if they do.

Zone names (letters, digits, space, `_`, `-`, starting with a letter) and band names (lower case) are
checked at startup. When zones overlap, the first one listed wins, so list inner zones first. A camera
that cannot be reached is retried with a delay that grows to one minute.

## Backups
Back up the `core-data` volume (events, accounts). Backups are copies that retention and deletion
cannot reach: encrypt them and expire them on the same schedule.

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
