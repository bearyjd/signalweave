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
stopped and a moved server, a new password, a Pi without the package index, and removal. A Pi fresh from the SD card and a reboot
of the Pi were not tried.

Contents: [What you need](#1-what-you-need) · [Server](#2-the-server) · [Dashboard](#3-open-the-dashboard) ·
[Pi](#4-the-pi) · [Real sensors](#5-real-sensors) · [Look after it](#6-look-after-it) ·
[When something is wrong](#7-when-something-is-wrong) · [Remove it](#8-remove-it)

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
[A Pi without internet](#a-pi-without-internet)).

**Network:** give both a fixed address in your router. The server's address is written into its certificate and into each
Pi, so a server that changes its address loses its nodes until you [move them](#the-server-has-a-new-address). The Pi has to reach port 8883 on the server. If the server has a
firewall, open 8883 and 8443 for your own network only. Never forward them from the internet.

## 2. The server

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
`python3 scripts/signalweave_init.py --reset-admin`.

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
own name. Never use one name on two machines.

**Let the dashboard change this node** (switch its sensors on and off, draw camera zones): add `--remote-settings` to the install
command, now or later. Without it, the node takes no settings from the server.
To take it back, delete `command.key` in the node's directory on the Pi and restart the service.

## 5. Real sensors

Change one sensor at a time and look at the dashboard after each. The names are `gps`, `sdr`, `cam` and `wx`:

```sh
python3 scripts/pi_deploy.py sensor list --host user@192.168.1.60
```

Every change can be undone: `sensor use gps sim-gps` goes back to the simulated one. If the new settings cannot be used, the old
ones stay. If the device does not answer, the command shows what the node says about it, and the other sensors go on.

**Weather** has no real type. Remove the simulated one: `sensor remove wx`.

The real sensors below are `hardware-dependent` or `experimental`: read [Hardware](HARDWARE.md) for what was measured. The
switch commands were tried on the Pi with simulated types and with a radio whose driver was missing. The GPS was
also switched to a real receiver indoors: the node read it and reported "no fix". A fix, a radio and a camera were not tried there.

### GPS

Plug the receiver in. On the Pi: `sudo apt install gpsd gpsd-clients`, then `cgps`. It has to show a fix, which can take
several minutes and needs a view of the sky. Then, on the server:

```sh
python3 scripts/pi_deploy.py sensor use gps gpsd --host user@192.168.1.60
```

### Radio (bladeRF, receive only)

On the Pi, install the driver, then check that the radio is listed. The board's FPGA image is described in
[Hardware](HARDWARE.md):

```sh
sudo apt install bladerf soapysdr-tools soapysdr-module-bladerf python3-soapysdr python3-numpy
SoapySDRUtil --find="driver=bladerf"
```

Then, on the server:

```sh
python3 scripts/pi_deploy.py sensor use sdr sdr --host user@192.168.1.60
```

It measures one band at 915 MHz until you set others ([Real sensors in the reference](DEPLOYMENT.md#real-sensors)).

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

Later switches of this camera keep its masks and zones. The dashboard cannot show the picture of a camera on another machine, so
check a mask by walking through the masked part: nothing may be counted.

## 6. Look after it

With more than one node on a Pi, add `--node porch` to these commands. `$PI` stands for `user@192.168.1.60`.

| You want to | Command |
|---|---|
| see how a node is | `python3 scripts/pi_deploy.py status --host $PI` |
| read its log | `python3 scripts/pi_deploy.py logs --host $PI` (`--follow` goes on until Ctrl-C) |
| go back to the version before | `python3 scripts/pi_deploy.py rollback --host $PI` |
| back up the server | `python3 scripts/server_upkeep.py backup` |

**Status** shows how many events wait for the server, and how long ago it last confirmed one: at most about five minutes. A
few waiting are normal. If the number grows, the node cannot deliver: it keeps
up to 100,000 events and sends them when the server is back.

**The log** of the Pi is kept in memory by Raspberry Pi OS, so it starts anew at each reboot.

### Update

The server first, then each Pi:

```sh
git pull
python3 scripts/server_upkeep.py upgrade
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch      # with --vision if it has a camera
```

The server's upgrade makes a backup first and goes back by itself if the new version is not healthy. On the Pi your settings and
waiting events stay, the version before is kept for `rollback`, and older ones are deleted. Running the command twice
changes nothing, and running it again after it was cut off finishes it.

### Back up

`server_upkeep.py backup` writes a directory below `backups/` with the events, the accounts and all secrets. Copy it to
another disk and protect it like the server itself. [Restoring](DEPLOYMENT.md#restore) is in the reference; try it once before
you need it. On a Pi, `edge.toml` has the sensors, and `remote.json` what was changed from the dashboard, if anything was:

```sh
scp user@192.168.1.60:.local/share/signalweave/porch/edge.toml porch-edge.toml
scp user@192.168.1.60:.local/share/signalweave/porch/remote.json porch-remote.json   # "No such file" if nothing was
```

### After a power cut

The Pi starts by itself if `status` says so under "after a reboot". The server **does not**: sign in and run
`python3 scripts/signalweave_init.py` again. It changes nothing and starts what is stopped. Nothing is lost meanwhile, because the
nodes keep their events. There is [an example for starting it at boot](DEPLOYMENT.md#after-a-host-reboot), not tested yet.

### Once in two years

The server's certificate lasts 825 days, and the dashboard warns before it ends:
`python3 scripts/signalweave_init.py --reissue-certs`. The CA certificate stays the same, so the Pis and browsers need nothing.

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
| `the Python packages could not be installed` | The Pi has no internet access. See [below](#a-pi-without-internet) |
| `the clock is not synchronised` | Wait a few minutes after the start. If it stays, `timedatectl` on the Pi says more |
| the log says the login was refused | The password was changed on the server: install again with `--replace-credentials` |
| `running  NO`, with a reason | Mostly a slip in `edge.toml`. Correct it, then on the Pi: `systemctl --user restart signalweave-edge-porch` |
| a sensor is `degraded` | `logs` names the reason, for example a missing driver or an unplugged device |
| `Another command is working on this node` | Wait until the other one is done |
| Nothing helps | [When a node does not report](DEPLOYMENT.md#when-a-node-does-not-report) goes through every link of the chain |

### The server has a new address

Give the server its old address back if you can. Otherwise, on the server:

```sh
python3 scripts/signalweave_init.py --reissue-certs
python3 scripts/pi_deploy.py --host user@192.168.1.60 --node porch --server-moved      # for each Pi
```

The first command makes certificates for the new address and restarts the server. The second changes the address on the Pi and
keeps its settings and waiting events. It is refused if the Pi belongs to another server. `rollback` does not go back
across a move.

### A Pi without internet

On a Pi with the same system that has internet access, collect the packages, then carry the directory over:

```sh
python3 -m pip download --only-binary=:all: --dest wheels "paho-mqtt>=2" "jsonschema>=4.20"
```

Install with `--wheels /home/user/wheels`, the directory's full path on the Pi. If the Pi already has an environment with the
packages, use `--python /path/to/venv/bin/python` instead. These two ways do not check the versions against this folder, and
`--wheels` does not bring the camera packages.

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
| `releases/`, `current`, `previous` | the installed versions |
| `mqtt.password`, `command.key` | this node's secrets |
| `remote.json` | what was changed from the dashboard |

## 8. Remove it

**A Pi:**

```sh
python3 scripts/pi_deploy.py remove --host user@192.168.1.60 --node porch
python3 scripts/init_secrets.py secrets --revoke porch
podman restart signalweave_mqtt_1
```

The first command stops the service and deletes the node's directory. It refuses while events wait for the server; `--discard`
deletes them. The others take the node's login away. Its events stay on the server until their age limit, or until you delete them
on the dashboard under Admin, Export or delete. **Forget** in the Nodes table takes it off the list.

**The server, with all its data. This cannot be undone:**

```sh
podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile full down -v
```

Then delete the folder, your backups, and the CA certificate from your browsers and phones.

## Read on

[Operator handbook](OPERATOR-HANDBOOK.md): daily use · [Deployment](DEPLOYMENT.md): every setting, Home Assistant, metrics ·
[Pi operations](PI-OPERATIONS.md): recovery, long trials · [Privacy](PRIVACY.md) · [Hardware](HARDWARE.md)
