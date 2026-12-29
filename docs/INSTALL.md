# Install SignalWeave

From nothing to a dashboard that shows data from a Raspberry Pi, and how to look after it. Allow about half an hour.
Every step works with **simulated sensors** first, so you need no radio, camera or GPS to begin.

```
 Raspberry Pi (the node)                      Linux computer (the server)
 sensors → edge service → queue on disk  ──→  broker → core → dashboard  ←── your browser
                                       TLS
```

All commands are typed **on the server, in the SignalWeave folder**, also those that change the Pi. Replace what these
examples use with your own:

| In the examples | What it is |
|---|---|
| `192.168.1.50` | the server's address on your network |
| `user@192.168.1.60` | the account on the Pi, and the Pi's address |
| `porch` | the node's name: lower-case letters, digits and `-`. It appears on the dashboard |

**Status: experimental.** Tried on 2026-12-23 with one Raspberry Pi 5 (Raspberry Pi OS on Debian 13), a server on one amd64
Linux computer (rootless podman, other port numbers) and simulated sensors: install, update, rollback, sensor changes, a
stopped and a moved server, a new password, a Pi without the package index, and removal. On 2026-12-24 the owner restarted
that Pi, with a real `gpsd` and the other sensors simulated: the node came back by itself. It sent its last event before 03:05:42
UTC and its first report after the restart at 03:06:06 UTC; no event was lost and the queue was empty. One restart, of one Pi. A power cut and
a Pi fresh from the SD card were not tried.

Contents: [What you need](#1-what-you-need) · [Server](#2-the-server) · [Dashboard](#3-open-the-dashboard) ·
[Pi](#4-the-pi) · [Real sensors](#5-real-sensors) · [Look after it](#6-look-after-it) ·
[When something is wrong](#7-when-something-is-wrong) · [Without internet](#8-without-internet) ·
[Remove it](#9-remove-it)

## 1. What you need

**Server:** a 64-bit Linux computer that stays on, with `git`, `openssl`, Python 3.11 or later, and rootless `podman` with
`podman-compose`. On Debian or Ubuntu:

```sh
sudo apt install git openssl podman podman-compose
```

On **Ubuntu** also do [the one step for the broker](DEPLOYMENT.md#ubuntu-hosts-apparmor-confines-the-containerised-broker),
or the broker cannot be stopped.

**Pi:** Raspberry Pi OS, 64-bit, 2023 (Bookworm) or later. Turn SSH on in Raspberry Pi Imager when you write the card. It needs
about 300 MB of free space, or 1 GB with a camera (which needs the 2025 system, Trixie, or later), and internet access while it is installed (without it, see
[Without internet](#8-without-internet)).

**Network:** give both a fixed address in your router. The server's address is written into its certificate and into each
Pi, so a server that changes its address loses its nodes until you [move them](#the-server-has-a-new-address). The Pi has to reach port 8883 on the server. If the server has a
firewall, open 8883 and 8443 for your own network only. Never forward them from the internet. No router, or one without internet? See
[Without internet](#8-without-internet).

## 2. The server

If you keep [your own copy](HOSTING.md), clone that address instead.

```sh
git clone https://github.com/bearyjd/signalweave.git
cd signalweave
python3 scripts/signalweave_init.py --check
```

The check changes nothing. It says what to do about each problem. When it is content, install. Use your own time zone
and node name:

```sh
python3 scripts/signalweave_init.py --node porch --timezone Europe/Berlin
```

The first run downloads and builds the server image, which takes some minutes. At the end it prints the address of the
dashboard, where the CA certificate is, and the **password of the first admin, once**. Write it down. If you lose it:
`python3 scripts/signalweave_init.py --reset-admin`. If you turned on a second step at sign-in and lost the phone and the recovery codes: the same with
`--reset-second-step`.

If you work on the server over SSH, or it has no desktop session of yours, also run `sudo loginctl enable-linger "$USER"`. Without it the
server stops when you sign out. To start it after a reboot too, see [After a power cut](#after-a-power-cut).

If the computer already has a server image from an earlier try, it is **kept**, even if this folder is newer. The check and
the install then say `server_image` WARN. For a first install, add `--rebuild` to the command: the image is built anew. A
server that has data, also a stopped one, gets the new version with the [update](#update), which makes a backup first.

The folder now has `signalweave.env` (settings) and `secrets/` (keys and passwords). Keep `secrets/` private, and keep the
folder: updates and the Pi commands use it.

## 3. Open the dashboard

Open `https://192.168.1.50:8443`. The browser warns, because it does not know your server's certificate yet. Make it known
once per device, with the file `secrets/ca.crt`. It is not secret. Copy it to the device by USB stick or your own file
share. Never copy anything else out of `secrets/`.

| Device | How |
|---|---|
| Firefox | Settings → Privacy & Security → View Certificates → Authorities → Import, tick "identify websites" |
| Chrome, Edge on Linux | Settings → Privacy and security → Security → Manage certificates → import it as an authority |
| Windows | open the file → Install Certificate → place it in "Trusted Root Certification Authorities" |
| macOS | open the file in Keychain Access, then set it to "Always Trust" |
| Android | Settings, search for "CA certificate", install the file |
| iPhone, iPad | open the file, install the profile in Settings, then General → About → Certificate Trust Settings → switch it on |

(Menu names differ between versions. These steps were not tried on every device.) Whoever has `secrets/ca.key` can make
certificates that these devices accept: keep it private.

Sign in as `admin`. The dashboard says that no node has reported yet. That is right.

## 4. The Pi

Once, let the server sign in to the Pi without a password. Compare the fingerprint it shows, then type the Pi's password:

```sh
ssh-keygen -t ed25519          # only if you have no SSH key yet; press Enter at each question
ssh-copy-id user@192.168.1.60
```

Look first whether everything is ready. This changes nothing:

```sh
python3 scripts/pi_deploy.py check --host user@192.168.1.60 --node porch
```

```
  ok    Python 3.13.5
  ok    service manager for this account
  ok    Python virtual environments
  ok    107641 MiB free
  ok    starts by itself after a reboot
  ok    clock is set from the network
  ok    server 192.168.1.50 port 8883
```

`STOP` has to be solved first, and the line says how. `note` can wait. Most new Pis show a note about the reboot. Do that
now, on the Pi, or the node stays off after a power cut until someone signs in: `sudo loginctl enable-linger user`.

Then install:

```sh
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch
```

```
porch runs src-9e01743b4c21 and the server confirms its data.
```

That line comes only after the server has confirmed an event from this Pi. If it says that the server has **not** confirmed any
data yet, it gives the reason from the node's log.

The dashboard now shows `porch` with four sensors marked SIMULATED.

**What it did.** It sent the program, the CA certificate and this node's password over SSH, and nothing else from
`secrets/`. On the Pi everything is in `~/.local/share/signalweave/porch`, with one service of your account. It used no root
rights. Python packages come from the package index (PyPI) in fixed versions, checked against the checksums in this
folder. The system's own packages are not touched.

**More Pis:** `python3 scripts/signalweave_init.py --node garden`, then the same commands with `--node garden`. Each Pi needs its
own name. Never use one name on two machines. In one step, from the server's folder, with the same options as an install:

```sh
python3 scripts/pi_deploy.py add --host user@192.168.1.61 --node garden
```

This looks for slips in the command and whether the Pi answers, then makes the login if there is none, which restarts the server's containers for a moment, and then installs the Pi. (If you gave the server
a `--project` name of its own, use the two commands.) If the server listens on a public address or on every network (`0.0.0.0`, written into
`signalweave.env` by hand), add `--allow-public-bind`, here and to every `signalweave_init.py` command.

**Let the dashboard change this node** (switch its sensors on and off, draw camera zones): add `--remote-settings` to the install
command, now or later. Without it, the node takes no settings from the server.
To take it back, delete `command.key` in the node's directory on the Pi and restart the service. The node then starts with the
sensors of `edge.toml`; the masks of prepared choices (below) still count.

**Prepare the real sensors, so that you can switch to them in the dashboard** (experimental: tested in software, not yet on a
Raspberry Pi). Add `--offer` with what you will connect:

```sh
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --remote-settings --offer gps=gpsd,sdr=sdr,wx=absent
```

Nothing changes yet: the sensors stay simulated. In the dashboard, **Finish setting up** and Admin, **What a sensor is**, then have a
button for each. The server never learns the settings, only the names; `wx=absent` stands for "there is no weather sensor".
Starting a real sensor asks for your password again.
A radio chosen this way offers no Scan. For that, switch it with `sensor use` and a fixed gain ([Search with the radio](#search-with-the-radio-experimental)).

- A camera needs `--vision` and `cam=camera` as well. **Offer one only if an admin may start it at any time**: whoever has an
  admin's password can. Set its mask first, on the Pi's side:
  `python3 scripts/pi_deploy.py sensor offer cam camera --set 'masks=[...]' --set detector=yolox --set model=models/yolox_nano.onnx --host ...`
  ([how a mask is written](#camera)). Every mask of a sensor applies to each of its choices, if it is written correctly. If you edit
  `edge.toml` by hand and one block has a slip, no choice of that sensor is offered; look at `logs`, because a mask with a slip hides nothing.
- Give a choice a name with `sensor offer gps gpsd roof`, take it back with `sensor withdraw gps roof` (that also
  deletes `edge.toml.bak`, which could still hold its settings; other changes keep that file, with the same access rights). Do not put an address
  or a person's name in it: operators see it.
- `sensor use` in the terminal always wins: it ends what was chosen in the dashboard.
- If the node keeps crashing after a choice, it goes back to what was installed and says so.

**Let the dashboard change the version of this node** (experimental: [tried on one Raspberry Pi](../research/HARDWARE-BENCHMARKS.md), without a power cut): add
`--remote-settings --remote-updates` to the install command. See [Update from the dashboard](#update-from-the-dashboard).

## 5. Real sensors

Change one sensor at a time and look at the dashboard after each. The names are `gps`, `sdr`, `cam` and `wx`:

```sh
python3 scripts/pi_deploy.py sensor list --host user@192.168.1.60
```

Every change can be undone: `sensor use gps sim-gps` goes back to the simulated one. If the new settings cannot be used, the old
ones stay. If the device does not answer, the command shows what the node says about it and ends with exit status 3, and the
other sensors go on. (0 is done, 1 is not done.) No fault in the first 10 seconds is no proof: look at the dashboard.

**Weather** has no real type. Remove the simulated one: `sensor remove wx`.

The real sensors below are `hardware-dependent` or `experimental`: read [Hardware](HARDWARE.md) for what was measured. The
switch commands were tried on the Pi with simulated types and with a radio whose driver was missing. The GPS was
also switched to a real receiver indoors: the node read it and reported "no fix".

### GPS

Plug the receiver in. On the Pi: `sudo apt install gpsd gpsd-clients`, then `cgps`. It has to show a fix, which can take
several minutes and needs a view of the sky. Then, on the server:

```sh
python3 scripts/pi_deploy.py sensor use gps gpsd --host user@192.168.1.60
```

**This does not send where the Pi is, if the GPS was simulated until now** and you never set `position=true` for it. Only the fix, its time, the time quality and the number of
satellites are sent. A GPS that is real in `edge.toml` already goes on as it was, with or without the place. The command says which it is.
If it says nothing about the place, the node has an older version, which sends it: update the node first. If you need the place as well, ask for it:

```sh
python3 scripts/pi_deploy.py sensor use gps gpsd --set position=true --host user@192.168.1.60
```

Then the node sends its exact latitude and longitude once a minute. The server keeps them for 90 days, unless you set another time for
"Standard data" under Admin, and they are in its backups for as long as you keep those. Admins and operators can see them, viewers cannot.
`--set position=false` ends it for new readings. It does not delete what is stored already (Admin, Export or delete), and readings that
still wait on the node are sent as they are.

The setting stays when you update the node or switch this sensor again. A GPS whose block in
`edge.toml` does not say sends its coordinates: that is so for one that an older version
set up, and for a block written by hand. A version from
before 2026-12-24 does not know the setting: after a `rollback` to one, coordinates are sent again.

To record when the node travels (in a car; experimental, not tried on the road). It needs no position:

```sh
python3 scripts/pi_deploy.py sensor use gps gpsd --set motion=true --host user@192.168.1.60
```

Update the server before the node ([A node in a car](DEPLOYMENT.md#a-node-in-a-car-experimental)).

### Radio (bladeRF, receive only)

On the Pi, install the driver, then check that the radio is listed. How to get the board's FPGA image:
[bladeRF FPGA image](PI-CHECKLIST.md#bladerf-fpga-image-needed-once-per-host).

```sh
sudo apt install bladerf soapysdr-tools soapysdr-module-bladerf python3-soapysdr python3-numpy
SoapySDRUtil --find="driver=bladerf"
```

The second command shows the radio's serial number: leave it out when you pass the output on. The node's log does not have it.

**The FPGA image, the radio's firmware and the driver library (`libbladeRF`) have to fit each other.** If they do not, the radio may
still start and deliver wrong data. `bladeRF-cli -e version` shows all three. What was measured, on one bladeRF 2.0 micro xA9 with
firmware 2.6.0:

| FPGA image | libbladeRF | Result |
|---|---|---|
| 0.14.0 | 2.5.0, from Debian 13 | Wrong: three of four samples are repeats. Measurements carry `rate_corrected` and `overflow` |
| 0.14.0 | 2.6.0 | The library refuses the radio and asks for a newer FPGA image |
| 0.16.0 | 2.5.0, from Debian 13 | No repeats, but every measurement was marked `overflow` |
| 0.16.0 | 2.6.0, with the SoapySDR module built for it | Clean in short checks at 1, 2 and 5 million samples a second |

So the packages above alone did not give a clean radio. Never mix a library with a module built for another version of it.
[How the last row was set up](../research/overnight/20261221-radio-install/INSTALL.md).

Then, on the server:

```sh
python3 scripts/pi_deploy.py sensor use sdr sdr --host user@192.168.1.60
```

If you built the driver yourself, in a directory of its own, name that directory by its full path on the Pi. It is the right one if
`SOAPY_SDR_ROOT=/home/user/radio SoapySDRUtil --info` lists your `bladerf` module there. The setting is kept when the node is
updated, but give it again each time you switch this sensor (tested in software, not yet with a radio):

```sh
python3 scripts/pi_deploy.py sensor use sdr sdr --set driver_root=/home/user/radio --host user@192.168.1.60
```

It measures one band at 915 MHz until you set others ([Real sensors in the reference](DEPLOYMENT.md#real-sensors)).

### Search with the radio (experimental)

A signal strength meter to look for something that transmits. Install the node with `--remote-settings`, and give the radio a fixed gain:

```sh
python3 scripts/pi_deploy.py sensor use sdr sdr --set gain_db=30 --host user@192.168.1.60
```

Then, on the dashboard, open **Radio**, choose your country and press **Scan** (admins). Switching this sensor writes its settings anew:
give `gain_db` (and `driver_root` or bands of your own, if you use them) again each time, or the Scan is gone. Read
[Sweep](DEPLOYMENT.md#sweep-search-your-car-and-belongings-experimental) for what it can miss.

### Camera

Before you point a camera anywhere, read [Privacy](PRIVACY.md). No picture leaves the Pi and none is stored. The node sends only
what it counted.

First install the camera packages and the detector model. The model is downloaded to the server once and then sent to the Pi:

```sh
python3 scripts/fetch_model.py
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --vision --remote-settings
```

Use `--vision` on every later install of this node too; without it the command refuses. Then switch the camera:

```sh
python3 scripts/pi_deploy.py sensor use cam camera --set detector=yolox --set model=models/yolox_nano.onnx \
    --host user@192.168.1.60
```

Without the two `--set` options it reports movement only and counts no vehicles. If the Pi has more than one camera,
`--set source=1` takes the second instead of the first. (To use both, add a second block to `edge.toml` by hand.) For a network
camera write `--set "source=?"`: the command then asks for the address without showing it, because it can hold a password. Then draw the zones on the dashboard; **Finish setting up** on its first page leads through what is left.

If a part of the picture must never be looked at (a neighbour's window), give a mask **in the same command**, so that the camera
never runs without it. The corners are parts of the width and height, from the top left. This one covers the left fifth:

```sh
    --set 'masks=[{"name": "neighbour", "polygon": [[0,0], [0.2,0], [0.2,1], [0,1]]}]'
```

To be told when the camera gets stuck on one picture, add `--set 'view_checks=["frozen"]'`. This is experimental and off by
default, because it was not measured yet that a good camera never repeats a picture
([details](DEPLOYMENT.md#real-sensors)). A later switch of the camera drops it unless you give it again.
The list can also hold `"blocked"` and `"moved"`: a note beside the figures when the camera seems covered or turned away. They are
experimental and off by default too.

Later switches of this camera keep its masks and zones. The dashboard cannot show the picture of a camera on another machine, so
check a mask by walking through the masked part: nothing may be counted.

## 6. Look after it

With more than one node on a Pi, add `--node porch` to these commands. `$PI` stands for `user@192.168.1.60`.

| You want to | Command |
|---|---|
| see how a node is | `python3 scripts/pi_deploy.py status --host $PI` |
| read its log | `python3 scripts/pi_deploy.py logs --host $PI` (`--follow` goes on until Ctrl-C) |
| go back to the version before | `python3 scripts/pi_deploy.py rollback --host $PI` |
| prepare a choice for the dashboard | `python3 scripts/pi_deploy.py sensor offer gps gpsd --host $PI` |
| back up the server | `python3 scripts/server_upkeep.py backup` |

**Status** shows how many events wait for the server, and how long ago it last confirmed one: at most about five minutes. A
few waiting are normal. If the number grows, the node cannot deliver: it keeps
up to 100,000 events and sends them when the server is back.

**The last warning** in `status` is from the time since the node was last started. If the node does not run, it is the last one there is.

**The log** of the Pi is kept in memory by Raspberry Pi OS, so it starts anew at each reboot.

### Volumes left behind

Until 2026-12-26 each update, and each other step that made the broker's container again, left two empty volumes without a name behind. New containers of the broker have none. The last two stay behind
when an older server is updated, and a server that goes back to an older folder makes new ones there. They take almost no room, but podman has 2048 locks for all containers and volumes of a user,
also those of other programs. With none left, nothing new can start. This shows how many are free, and how many unused volumes without a name there are:

```sh
podman info --format '{{.Host.FreeLocks}}'
podman volume ls --filter dangling=true --format '{{if .Anonymous}}{{.Name}}{{end}}' | grep -c .
```

The next command removes only volumes without a name that no container uses and that have nothing in them, of all programs of this user. `rmdir` refuses a folder with anything in it, also if that was written a moment ago, and says "Directory not empty": that volume stays.

```sh
list=$(podman volume ls --filter dangling=true --format '{{if .Anonymous}}{{.Name}}{{end}}') || { echo "podman does not answer: nothing is removed"; list=; }
for v in $list; do
  podman unshare rmdir "$(podman volume inspect --format '{{.Mountpoint}}' "$v")" && podman volume rm "$v"
done
```

One with something in it may be the data of another program: look into it before you remove it. Do not use `podman volume prune` for this: it also takes volumes with a name and with data, such as those of a server that is stopped with `down`.

### Update

The server first, then each Pi. Keep this order: an older server refuses what a newer node may send, such as lines, or the
settings of a camera or radio, and what it refused is lost.

```sh
git pull
python3 scripts/server_upkeep.py upgrade
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch      # with --vision if it has a camera
```

Without internet: [from a bundle](#update-from-a-bundle). The server's upgrade makes a backup first and goes back by itself if the new version is not healthy. On the Pi your settings and
waiting events stay, the version before is kept for `rollback`, and older ones are deleted. A version from before the lines (ADR-0038) counts
at none. When it next saves its settings it also loses the lines that the server sent, and that some were taken away: send them again after the
next update. `rollback` names the cameras this is about. Running the command twice
changes nothing, and running it again after it was cut off finishes it.

### Update from the dashboard

Experimental: [tried on one Raspberry Pi](../research/HARDWARE-BENCHMARKS.md), also with two versions that failed on purpose, but without a power cut. **Try it first with a Pi that you can reach.** The new version still comes from a terminal;
when it starts, and going back, is then a button.

1. Once for each node, install it with `--remote-settings --remote-updates`. It stays on until you install with `--no-remote-updates`.
2. Bring the new version to the Pi without starting it:
   `python3 scripts/pi_deploy.py --stage-only --host user@192.168.1.60 --node porch --also garden=user@192.168.1.61`
   (`--also` for each further node; `--vision` as at the install if they have a camera). For Pis without internet add
   `--bundle ~/signalweave-<version>`, with a bundle made from the new version ([how](#make-the-bundle)). If the server itself was installed from a bundle and the Pi has internet, `--online` in its place. The switch itself needs no internet.
   With `--vision` the packages are prepared, but not the detector model: a version that needs another model has to be installed with the usual command.
3. In the dashboard, Admin, **Versions**, press **Switch to**. It asks for your password, and for a code if you have a second step. The same card has **Go back to** afterwards.

Each version has Python packages of its own, unless you install with `--python`. A file that you put among those of the version that runs, for example the path of a radio driver that you built, is not in the new one: copy it there between steps 2 and 3.

The node stops for some seconds and starts the new version. If the server gets no event from it within five minutes, or if it stops
within half a minute after the first one, the node goes back to the version before by itself, and the card says why. Settings, zones, lines and waiting events stay. It does the same if the server cannot be reached
during that time, so update the server first and switch the nodes when it runs.

A version that keeps its files in another way is not offered there: use the command above. So is every version from before this was
built. A version that did not work stays on the Pi and is still offered. If its files were damaged, the command of step 2 makes it anew; until that is done it is not
offered. `status` on the Pi shows how the last switch ended, and `logs` has the details. Both also work during a switch. Other commands have to wait until it is over, which
takes up to about six minutes (more if a version hangs when it is stopped), and say so. If you stop the node's service during a switch, the version before is started; stop it again if it is to stay off.

### Update the server from the dashboard

Experimental. Tried with real podman and systemd in a container, **not on a real server yet**, so do it the first time when you can reach the server. A version is still made ready at the server;
the switch, the way back and a backup are then buttons.

1. Once, on the server: `python3 scripts/server_helper.py install --updates`. It also starts the server [after a power cut](#after-a-power-cut).
2. For each new version, on the server: `git pull`, then `python3 scripts/server_upkeep.py prepare`. The server runs on as it was.
   A server [from a bundle](#update-from-a-bundle): bring the bundle, move the folder as shown there, then `server_upkeep.py prepare --bundle DIR`.
3. In the dashboard, Admin, **Server**, press **Switch to**. It asks for your password, and for a code if you have a second step.

A backup is made first. The dashboard is away for some minutes, the page waits for it, and the nodes keep their events. If the new version is not healthy, the
server goes back by itself and the card says so. **Go back to** is offered for 7 days, as long as the folder and `signalweave.env` stay as they were at
the switch. After the next `git pull` that changes the compose file, the broker settings or these scripts, or a change of `signalweave.env`, the card says so, and
the way back is a command at the server: `server_upkeep.py rollback` with the directory of the backup from just before the switch, as in
[Upgrade and roll back](DEPLOYMENT.md#upgrade-and-roll-back). In the same way, do not change the folder or `signalweave.env` between `prepare` and the switch: the helper then refuses, and `prepare` has to run again.

The backups are in `backups/`, or where `install --updates --to DIR` says. They hold personal data and all keys. The helper makes at most 8 and deletes
none; when 8 are there, move or delete some. To end all this but the start after a reboot: `install --no-updates`.
A server [from a bundle](#update-from-a-bundle) is switched only to what `prepare --bundle` loaded (tried with a stand-in for podman only). Not for PostgreSQL.

### Back up

`server_upkeep.py backup` writes a directory below `backups/` with the events, the accounts and all secrets. Copy it to
another disk and protect it like the server itself. [Restoring](DEPLOYMENT.md#restore) is in the reference; try it once before
you need it. On a Pi, `edge.toml` has the sensors, and `remote.json` what was changed from the dashboard, if anything was:

```sh
scp user@192.168.1.60:.local/share/signalweave/porch/edge.toml porch-edge.toml
scp user@192.168.1.60:.local/share/signalweave/porch/remote.json porch-remote.json   # "No such file" if nothing was
```

### After a power cut

The Pi starts by itself if `status` says so under "after a reboot". The server does so only if you installed the helper for it, once, as the user
who installed the server and without `sudo`:

```sh
python3 scripts/server_helper.py install
```

It prints one more command if your account needs it: `sudo loginctl enable-linger <you>`, for an administrator. Without that nothing starts before you sign in.
`python3 scripts/server_helper.py status` says whether it works, and `remove` takes it away. What you had stopped stays stopped, and an upgrade that was cut off is undone first, or finished if the new version had already stored something.
Experimental. Tried with real podman and systemd in a container, **not with the reboot of a real computer**: restart the machine once and look.

Without the helper: sign in and run
`python3 scripts/signalweave_init.py` again (with `--allow-public-bind` if the server listens on a public address or on `0.0.0.0`). It changes nothing and starts what is stopped. Nothing is lost meanwhile, because the
nodes keep their events. More is in [the reference](DEPLOYMENT.md#after-a-host-reboot).
If the server went back after an [upgrade from a bundle](#update-from-a-bundle), the command can say that the broker of this folder is not on this machine: do the `git checkout` that it gives, then run it again.

### Once in two years

The server's certificate lasts 825 days, and the dashboard warns before it ends:
`python3 scripts/signalweave_init.py --reissue-certs`. The CA certificate stays the same, and the new certificates keep the names the old ones have, so the Pis and browsers need nothing.

## 7. When something is wrong

Start with `check` and `status`. They name most of these themselves.

| What you see | What to do |
|---|---|
| `no SSH connection` | Is the Pi on, and is the address right? The line above it is ssh's own reason. After the Pi was set up anew: `ssh-keygen -R <address>`, then `ssh-copy-id` again |
| `the server has no account for …` | `python3 scripts/signalweave_init.py --node <name>` |
| `nothing answers at …` | The server is not running, or the port is wrong. On the server: `podman ps` should show three healthy containers; `python3 scripts/signalweave_init.py` starts them |
| `no connection to …` | A firewall on the server, or the Pi is in another network, such as a guest WiFi |
| `the server's certificate is not made out for …` | The server got another address or name: run the command it shows |
| `does not belong to this ca.crt` | `secrets/` was made anew. Install again with `--replace-credentials` |
| `refusing to redirect an enrolled node` | The server's address or port changed. [Move the node](#the-server-has-a-new-address) |
| `the Python packages could not be installed` | The Pi has no internet access. See [Without internet](#8-without-internet) |
| `The bundle … is damaged or not complete` | `added by macOS`: delete those files (`find <folder> -name '._*' -delete`). Else copy it again from where it was made. If the same file is named again, make a new one |
| `The bundle … does not fit this folder` | It was made from another version of SignalWeave. The message says how to bring the folder there; else make a new bundle |
| `the clock is not synchronised` | Wait a few minutes after the start. If it stays, `timedatectl` on the Pi says more |
| the log says the login was refused | The password was changed on the server: install again with `--replace-credentials` |
| `running  NO`, with a reason | Mostly a slip in `edge.toml`. Correct it, then on the Pi: `systemctl --user restart signalweave-edge-porch` |
| `server_image` WARN, or `ATTENTION, the server may run other code` | The server image is from another version of this folder. First install: add `--rebuild`. Server in use: `python3 scripts/server_upkeep.py upgrade` |
| a sensor is `degraded` or `failed` | `logs` names the reason, for example a missing driver, an unplugged device, or a setting in `edge.toml` that this sensor cannot use |
| `Another server_upkeep.py, signalweave_init.py or init_secrets.py is working on this server` | Wait until the other one is done. Nothing was changed. If nothing runs, the command in the message shows what holds it |
| `Line N of the settings file is not written plainly` | Open `signalweave.env` and write that line as `NAME=value`: no spaces around the `=`, no quotes, no `export`, a comment on a line of its own. Then run the command again. [Which commands stop for it](DEPLOYMENT.md#quick-start-scriptssignalweave_initpy) |
| `Another command is working on this node`, `The node is switching to another version` | Wait until that is done |
| `the packages do not work on this machine` | The version was taken away again, and the running one was not touched. The end of the line is Python's own reason |
| Nothing helps | [When a node does not report](DEPLOYMENT.md#when-a-node-does-not-report) goes through every link of the chain |

### The server has a new address

Give the server its old address back if you can. Otherwise, on the server:

```sh
python3 scripts/signalweave_init.py --reissue-certs
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --server-moved      # for each Pi, with --vision if it has a camera
```

On a server that was [installed from a bundle](#8-without-internet) the second command needs the bundle of the version that runs, or it is refused:

```sh
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --server-moved --bundle ~/signalweave-<version>      # with --vision if it has a camera
```

The first command makes certificates for the new address and restarts the server. The second changes the address on the Pi and
keeps its settings and waiting events. It is refused if the Pi belongs to another server. `rollback` does not go back
across a move.

### By hand on the Pi

The node keeps a copy of the installer, so the Pi can be looked after without the server:

```sh
cd ~/.local/share/signalweave/porch
python3 -I current/scripts/pi_install.py status --node porch    # also: logs, sensor, rollback, remove
```

| File | What it is |
|---|---|
| `edge.toml` | the node's sensors; change it, then restart the service |
| `spool.db` and the files beside it | events and counters: do not delete them |
| `releases/`, `current`, `previous`, `staged` | the installed versions: the one that runs, the one before, and one that waits for the dashboard |
| `updates`, `switch.json`, `switcher.py` | only with `--remote-updates`: that it is on, how far the last switch got, and the installer that carries it out |
| `mqtt.password`, `command.key` | this node's secrets |
| `remote.json` | what was changed or chosen from the dashboard |
| `remote.json.unreadable` | only if that file could not be read once: the node then switched its real sensors off. If only its owner or rights were wrong, stop the service, put them right, rename it back and start the service. What was changed from the dashboard since then is undone, so look at the sensors in Admin afterwards. To start afresh, delete both files |

## 8. Without internet

**Experimental, for a server on amd64 (x86_64); the Pi's side is hardware-dependent.** Everything that a server and its Pis would download is collected once, on a computer
with internet, in a folder: the *bundle*. From then on nothing is fetched from the internet.

**One question of SignalWeave can still leave the server** (the only one that the test below saw; what else the computer itself asks, such as time servers, is not SignalWeave's and was not tested). While the broker is stopped or restarts (also at an update, or when a node gets its account), podman asks the network's DNS server for the name `mqtt`, once or twice a second. It is only this name,
or `mqtt.` with the network's own domain; no data goes with it, and an answer cannot take the broker's place, because its certificate is checked. A network that watches its DNS will see it. Without a DNS server in the network it goes nowhere.

**git asks for the computer's own name** when it writes down who moved a folder, unless it has an e-mail address to write. If the name is not in `/etc/hosts`, that question goes to the DNS server too. So the
`git clone` lines below give the folder an address that means nothing. For a folder that you got in another way: `git -C ~/signalweave config user.email signalweave@localhost`.

| | |
|---|---|
| Tried, on one amd64 computer | `tests/offline_smoke.sh`: check, install, two nodes with simulated sensors, a version that fails, an update, a rollback, a backup, and a restore into an empty podman, with an older and a newer broker. It runs in a network that leads nowhere and counts what tries to leave: nothing but the one question named above. Every event that a node was told is stored was on the server |
| Tried on a Pi | only what [HARDWARE-BENCHMARKS.md](../research/HARDWARE-BENCHMARKS.md) lists |
| **Not tried** | a real closed network, a Pi together with a server in one, setting the clocks as described here, a computer that never had internet |

The order for a new site, each step explained below: [what each computer needs before](#before-you-go-there) · [make the bundle](#make-the-bundle) ·
[carry and compare it](#carry-it-and-compare-the-fingerprint) · [addresses](#addresses-without-a-router) and [clocks](#clocks-without-internet) ·
[the server](#the-server-from-a-bundle) · [each Pi](#a-pi-from-a-bundle). Later: [update](#update-from-a-bundle) · [restore](#restore-from-a-bundle) · [when there is internet](#when-the-server-gets-internet).

**Only the Pis have no internet?** Make the bundle with `--nodes-only` on a Linux computer with internet, which can be the server, and leave out the step for the server. **Only the router is missing, and the server
was installed with internet?** Then you need just the addresses and the clocks.

### Before you go there

These come from each computer's own system and are not in the bundle:

- **Server:** what [What you need](#1-what-you-need) lists, on Ubuntu with the step for the broker.
- **Pi:** the package `python3-venv` (`sudo apt install python3-venv`). `pi_deploy.py check` says if it is missing.
- **All:** a way to the right time, see [clocks](#clocks-without-internet). `chrony` for the server has to be installed now.

### Make the bundle

On an amd64 computer with internet, git, `python3-venv` and podman; for `--nodes-only` any computer with Linux will do, without podman (not Windows; macOS was not tried). For a server that runs already, the source has to be in the version that the server shall have; for `--nodes-only`,
in the one that it has (`git -C ~/signalweave rev-parse HEAD` on the server shows it).

```sh
git clone https://github.com/bearyjd/signalweave.git && cd signalweave
git checkout <version>                          # leave this out for the newest
python3 scripts/offline_bundle.py make          # only for Pis: make --nodes-only
```

This is the only step that uses the internet. It downloads about 85 MB from PyPI and GitHub, builds the server's image from the committed files, fetches the broker's, adds the source with its history,
and writes `signalweave-<version>` into your home folder: about 155 MB. With `--nodes-only` it is just the download. The Pi's packages are for the Python of the 2025 system (3.13, with a camera) and of the 2023 one
(3.11, without). `--no-camera` leaves the camera packages and the detector model out (with `--nodes-only` it is then about 1 MB), `--node-python 3.14` adds
another Python, `--out` names another place. Your own index or proxy (`pip.conf`, `PIP_…`, `https_proxy`) counts here; the hashes are asked for there too.
A server that is busy or a connection that breaks is tried again a few times.

At the end it shows the **fingerprint**, five groups of four characters. Write it down.

If you stop it while it builds, podman keeps its working containers (`podman ps -a --external` lists them) and a folder `buildah*` in `/var/tmp`. When no build
runs, `podman unshare rm -rf` with the path of that folder removes it. A folder ending in `.unfinished` has to go before the next try; `make` says so.

### Carry it, and compare the fingerprint

Copy the bundle to the server's own disk, from a USB stick or with `scp -r`. The fingerprint goes there **another way**, on paper or by phone: on the same stick it would prove nothing.

```sh
cd ~/signalweave-<version> && sha256sum SHA256SUMS     # the first 20 characters are the fingerprint
sha256sum --quiet -c SHA256SUMS                        # says nothing if every file is whole
```

Everything hangs on this: the programs that check the bundle later come out of it, and no check can say who made it. If the fingerprint is another one, or you have none to compare with, do not
go on. `START.txt` in the bundle has the steps from here too.

### Addresses without a router

With a router that works without internet, give fixed addresses there and go on with the clocks. Without one nobody hands out addresses. Give each machine its own in its network settings: the same first
three numbers, a different last one (`192.168.1.50` and `192.168.1.60`, mask 24), and leave the gateway empty. `ip -4 -brief address` shows what a machine has.

Without a gateway the setup command cannot find out by itself which address counts, so add `--bind 192.168.1.50` at the install. Without it, a `--host` that is an address of this computer is taken; if
there is none, the command stops before it makes or changes anything of the server (a file asked for with `--save-profile` is written all the same). `--bind 127.0.0.1` is for a trial on this computer alone: no Pi can connect.

A server that was installed elsewhere is moved with:

```sh
python3 scripts/signalweave_init.py --bind 192.168.1.50 --reissue-certs
```

The new certificates keep the names of the old ones, so `--host` names need not be repeated
([Certificate expiry](DEPLOYMENT.md#certificate-expiry)). Then [tell each Pi](#the-server-has-a-new-address) that has a node already, with `--bundle` if the server came from one. If the address is the one the server had before, nothing has to be moved.

### Clocks without internet

Computers normally get the time from the internet. Without it clocks drift apart, and most Pis have no
battery for theirs, so after a power cut they start with an old time. What goes wrong then:

| Wrong clock | What you see |
|---|---|
| on the Pi, before the day the certificate was made, or after it ends | the Pi does not connect: the certificate is "not valid at this time" |
| on the Pi, more than an hour ahead of the server | the server does not store the events, and the dashboard says that the clock seems wrong |
| on the Pi, by less, or behind | events are stored under a wrong time, so counts land in the wrong hour or on the wrong day |
| on the server | all of this for every node, and codes for the second step at sign-in are refused |

Ways to set it, the best first:

- **A time source on the network**: a router or GPS clock that offers NTP, or the server itself. For the server install `chrony` while there is
  internet (`sudo apt install chrony`), write these two lines to `/etc/chrony/conf.d/closed-network.conf`, then `sudo systemctl restart chrony`. A firewall has to let UDP port 123 in from your own network.

  ```
  allow 192.168.1.0/24
  local stratum 10
  ```

  On each Pi write this to `/etc/systemd/timesyncd.conf.d/closed-network.conf`, then `sudo systemctl restart systemd-timesyncd`:

  ```
  [Time]
  NTP=192.168.1.50
  ```

  All machines then agree with the server. Whether the server is right is up to you: compare it with a good watch now and then.
- **By hand**, on each machine, and on a Pi again after every power cut: `sudo timedatectl set-ntp false`, then
  `sudo timedatectl set-time "2026-12-25 14:30:00"` (the local time of that machine).

Set the server's clock **before** you make certificates. `timedatectl` on a Pi shows whether it is synchronised, and so does
`pi_deploy.py check`. On a server that is itself the source, the setup check can go on saying `ntp` WARN. These settings are the usual ones of the two programs; they were not tried with SignalWeave.

### The server from a bundle

```sh
git clone -c user.email=signalweave@localhost ~/signalweave-<version>/source.bundle ~/signalweave && cd ~/signalweave
python3 scripts/signalweave_init.py --check --bundle ~/signalweave-<version>
python3 scripts/signalweave_init.py --node porch --timezone Europe/Berlin --bundle ~/signalweave-<version>
```

Every problem is named before anything is changed. After a cut, repeat the command.
If it was cut off while it loaded an image, also with Ctrl-C, podman can leave large files in `/var/tmp` (`container_images_*`, `podman*`). If no podman command
runs, you can delete those of your user.

**From then on nothing is downloaded without being asked.** `signalweave.env` has the line `SW_PULL=never`. What would download stops before it changes
anything and says so: an update or a restore without `--bundle` whose images are not here, `pi_deploy.py` without `--bundle`. Backups work as usual.
If podman lost an image, for example after `podman system prune`, run the setup again with the same bundle. A server that was upgraded since keeps its own image and gets only the broker's from there. If its own image is
lost too, get that back first: run the setup without `--bundle`, and it says how. For the bundle, the folder has to stay on the bundle's version for that. It also has to fit what the server runs: if you updated the folder and a start now says that the broker's image is not the one that this folder names, finish
the update below, or go back with the `git checkout` that the message gives.

### A Pi from a bundle

On the server, whose folder has to be in the bundle's version, with the usual commands and `--bundle`:

```sh
cd ~/signalweave
python3 scripts/offline_bundle.py check ~/signalweave-<version>
python3 scripts/pi_deploy.py check --host user@192.168.1.60 --node porch --vision --bundle ~/signalweave-<version>
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --vision --bundle ~/signalweave-<version>
```

Leave out `--vision` for a Pi without a camera. `add` and `--stage-only` take `--bundle` too, also with `--also` and on nodes that are
[switched from the dashboard](#update-from-the-dashboard). The bundle is checked again and the Pi is
asked for its Python, processor and free space before anything is changed; there is no option to skip the check, and nothing is
fetched from the internet instead. A version from a bundle is the same as one that was installed online, so you can change
between the two.

- `add` runs the server's setup to make the account. So it stops, before the Pi is changed, if `signalweave.env` has a line
  [that is not written plainly](DEPLOYMENT.md#quick-start-scriptssignalweave_initpy), or if the server's address is not private (add `--allow-public-bind` if that is meant).
- **After a cut** (power, network, a closed laptop) repeat the command. What was left is cleared before anything is sent. A connection that falls silent
  while the packages are sent is given up after a minute and keeps no other install waiting.
- With `--bundle` or `--wheels` every setting of the Pi for another index or proxy is ignored, and pip looks nowhere else.
- **Without the server at hand:** copy the bundle's `wheels` folder to the Pi and use `--wheels /home/user/wheels`, its full path
  there, in place of `--bundle`; with `--vision` also copy `model/yolox_nano.onnx` of the bundle into `models/` of the
  SignalWeave folder you work from. The hashes are checked, with `add` before the account is made. A folder that you collected with `pip download` as an earlier version of this guide said is refused, because it
  has other versions: make a bundle.
- If the Pi already has an environment with the packages, use `--python /path/to/venv/bin/python`. Those are not checked.

### Update from a bundle

Make a new bundle from the new version and carry it as before, with its fingerprint: the third line below runs programs that came with it. If the server has internet and only the Pis have none, update it
[as usual](#update) and do only the last line, with a bundle in the server's new version.

First the folder, then the server, then each Pi:

```sh
cd ~/signalweave
git fetch ~/signalweave-<new version>/source.bundle HEAD && git merge --ff-only FETCH_HEAD
python3 scripts/server_upkeep.py upgrade --bundle ~/signalweave-<new version> --dry-run
python3 scripts/server_upkeep.py upgrade --bundle ~/signalweave-<new version>
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --bundle ~/signalweave-<new version>     # with --vision if it has a camera
```

The second line only goes forward. If git refuses it, you changed files here, or the bundle is from another line of the source: nothing was changed. If it says
`Already up to date`, the bundle is not newer than the folder. The server keeps running meanwhile, but do not start it with the setup command between the second and
the fourth line: it refuses, because the broker can be another one.

The upgrade checks all of the bundle, loads the images, makes a backup and starts the new server **and** the new broker. If the new version is not healthy, both go back by themselves. The same
does the `rollback` command that it prints, also later. After going back the folder is still the newer one: to start the old server
again with the setup command, first go back with the `git checkout` that the message gives. To try the update once more, only repeat the upgrade. After a power cut, repeat it too: it finishes, or names the command that does.
An older bundle is refused, and so is one whose source does not have the version that runs in its history. The images of before stay until you remove them.

A server that was installed with internet can be updated in this way too, if its version is in the history of the bundle. From then on it downloads nothing without being asked.
If that upgrade fails, or you go back later, the server has the broker and the settings of before again, and with them the right to download. The folder can name a newer broker than the one that then runs:
the message says so, with the `git checkout` to do before you use the setup command. The bundle of the version that already runs changes nothing on such a server; the command says so.

**With the switch in the dashboard** (experimental, tried with a stand-in for podman only; needs [the helper](#update-the-server-from-the-dashboard)): in place of
the third and fourth line, `python3 scripts/server_upkeep.py prepare --bundle ~/signalweave-<new version>`. It checks the bundle, loads the images and leaves the server
running as it is. Then press **Switch to** under Admin, Server. The bundle itself is not read again. Bringing it and moving the folder still need a terminal.

If such a server was stopped after the folder was moved, the upgrade asks for a start first, and the folder names a broker that is not here yet. The message has the commands: the folder back, the start, the folder forward again.

If git says that the folder is a *shallow clone* (made with `--depth`), the upgrade cannot compare the versions. It says so, and what helps.

### Restore from a bundle

**Keep the last bundle beside the backup.** Only together are they a server. The last line of `backup` names the version of the bundle that is needed, or a newer one. On the new computer carry and compare the bundle
as above, then:

```sh
git clone -c user.email=signalweave@localhost ~/signalweave-<version>/source.bundle ~/signalweave && cd ~/signalweave
python3 scripts/server_upkeep.py restore <backup> --bundle ~/signalweave-<version>
```

Add `--bind` with this computer's address if it is another one than before. A bundle that is older than the backup is refused before anything is made. Backups from before this function do not say from which commit the
server was: then only the form of the database is compared, and a line with ATTENTION asks you to see for yourself that the bundle is not older. If the server had a broker of your own
(`SW_BROKER_IMAGE`), the restored one gets that of the bundle, and a line says so. The rest is as in
[Restore](DEPLOYMENT.md#restore).

### When the server gets internet

```sh
python3 scripts/signalweave_init.py --online           # downloads the broker's image first, then restarts the server for a moment
git remote set-url origin https://github.com/bearyjd/signalweave.git && git fetch && git switch main   # or your own copy's address
python3 scripts/server_upkeep.py upgrade
```

If your settings file, secrets or project have other places or names, add `--env-file`, `--secrets` and `--project` as at the install. For a Pi that has internet although the
server had none, `pi_deploy.py` takes `--online`. For a backup of such a server on a new computer with internet, `server_upkeep.py restore` takes `--online`.

Do not start such a server with `podman-compose up` by hand if an image may be missing: without `--no-build`, compose itself would try to build it.

## 9. Remove it

**A Pi:**

```sh
python3 scripts/pi_deploy.py remove --host user@192.168.1.60 --node porch
python3 scripts/init_secrets.py secrets --revoke porch
podman restart signalweave_mqtt_1
```

The first command stops the service (and the one for switching versions) and deletes the node's directory. It refuses while events wait for the server; `--discard`
deletes them. The others take the node's login away. Its events stay on the server until their age limit, or until you delete them
on the dashboard under Admin, Export or delete. **Forget** in the Nodes table takes it off the list.

**The server, with all its data. This cannot be undone:**

If you installed the helper, first: `python3 scripts/server_helper.py remove`.

```sh
podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile full down -v
```

Then delete the folder, your backups, and the CA certificate from your browsers and phones.

## Read on

[Operator handbook](OPERATOR-HANDBOOK.md): daily use · [Deployment](DEPLOYMENT.md): every setting, Home Assistant, metrics ·
[Pi operations](PI-OPERATIONS.md): recovery, long trials · [Privacy](PRIVACY.md) · [Hardware](HARDWARE.md) ·
[Alerts to a phone or by mail](ALERTS.md) · [Anti-stalking tools](ANTI-STALKING.md) · [Timeline](DEPLOYMENT.md#timeline-experimental) ·
[Handover bundle](DEPLOYMENT.md#event-history-times-and-exports)
