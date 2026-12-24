# Pi 5 bring-up checklist

Fill this in on the Pi. Stop at the first failure and write it down. A feature becomes `proven` only when
its result is in research/HARDWARE-BENCHMARKS.md (test IDs B1-B10 are defined there). Order and reasons:
docs/HARDWARE.md. Everything is receive-only; nothing here transmits.

Start with `python scripts/pi_preflight.py` and paste the table into the first row of the results log.
It only lists what is present; it opens no camera and starts no radio.

| Step | Do | Pass when | Done | Result (paste into the log) |
|---|---|---|---|---|
| 0 | Run `scripts/pi_preflight.py`; note OS, kernel, firmware, power supply, cooling | Table saved | [ ] | |
| 1 (B9) | Boot on the 27 W supply; `vcgencmd get_throttled` at idle, then again after 30 min of load | `0x0`, no throttling | [x] | 2026-12-14: 30 min on 4 cores, max 67.5 C, `0x0` throughout, 5 V min 5.12 V |
| 2 (B7) | Start `gpsd`; check a fix; check whether PPS reaches the host; `chronyc tracking` over 24 h | Offset and jitter recorded | [ ] | |
| 3 | Run the simulated edge on the Pi against the real broker (`tests/compose_secure_smoke.sh` style, edge only) | Events reach the dashboard, node shows as reporting | [ ] | 2026-12-14: events reached core; dashboard and node status not checked. Simulated edge on the Pi, real TLS broker on the workstation; 848 events, none missing, cumulative over B8/B10 (80) and the 3 h soak |
| 4 (B8, B10) | Kill the broker for 2 min, restart it; pull the network cable and replug | Spool drains, no events lost | [ ] | 2026-12-14: broker stopped (`podman stop -t 5`) 4 times (2 min each) and the edge SIGKILLed once, backlog at 5 or fewer within 5 s; NOT done: cable pull, power cycle |
| 5 (B5) | `v4l2-ctl --list-formats-ext`; set up `/dev/signalweave/cam0`; measure fps at 720p | at least 15 fps at 720p | [ ] | |
| 6 (B6) | Run the detector on **recorded clips of your own property** (never a live feed on the first run); compare 2-3 models | fps and accuracy recorded; edge or server decided | [ ] | |
| 7 | Compare the dashboard zone map with what the camera sees; add masks for anything off your property | Zones line up; masks cover neighbours | [ ] | |
| 8 (B1) | `bladeRF-cli -p`; record model, firmware and FPGA versions | Versions recorded | [x] | 2026-12-14: bladeRF 2.0 micro xA9, firmware 2.6.0, FPGA 0.14.0 (host-loaded, see below) |
| 9 (B2, B3) | Short receive-only runs at 1, 5, 10, 20, 30 MSPS (10 min each); count overruns; CPU and temperature | Zero overruns at the rate you advertise | [ ] | 2026-12-14: clean up to 20 MSPS requested, 30 MSPS loses samples; the radio delivers 4.00x the requested rate (unexplained); B3 0.4% of a core |
| 10 (B4) | Camera, GPS and SDR together for several hours | No drops, no throttling | [ ] | 2026-12-14: partial only, bladeRF 10 MSPS + edge for 3 h, clean; camera and GPS not present |
| 11 (B10) | Pull a USB device while running; power-cycle the Pi | Adapter re-attaches, spool drains, node recovers on its own | [ ] | |

After each step: add a row to the results log (date, test, hardware and firmware, result, notes), then change
the feature's status in docs/HARDWARE.md only if the numbers support it.

## Setting up the Pi OS (as done on 2026-12-13)
Image: Raspberry Pi OS Lite (64-bit, Debian 13 "Trixie"), flashed with Raspberry Pi Imager with a host name, a user,
SSH with your public key, and the time zone. First login from the workstation: `ssh-copy-id <user>@<pi address>` once
(it asks for the Pi's password), after which nothing needs a password except `sudo`. Then, on the Pi:
```
sudo apt-get update && sudo apt-get install -y gpsd gpsd-clients chrony v4l-utils python3-venv python3-pip \
  libbladerf-dev bladerf soapysdr-module-bladerf soapysdr-tools usbutils
```
That gave bladeRF tools 1.9.0 (libbladeRF 2024.05), SoapySDR 0.8.1, chrony 4.6.1, gpsd 3.25. `gpsd` is installed but
not started until a GPS is attached; chrony is already synced to NTP. `scripts/pi_preflight.py` (run it over SSH with
`ssh <pi> python3 - < scripts/pi_preflight.py`, which writes nothing to the Pi) now also reports the Landlock and
seccomp state, whether `sudo` needs a password, the power supply the Pi negotiated, HDMI and USB state and which
tools are missing.

Measured on that Pi: the kernel (6.18.65+rpt) has **no Landlock**, so `type = "isolated"` plugins refuse to start
there (ADR-0011); seccomp is present.

For `scripts/pi_overnight.py`, with this checkout at `~/signalweave` on the Pi, build the receive counter and make the venv:
`mkdir -p ~/overnight/bin && gcc -O2 -o ~/overnight/bin/rxbench ~/signalweave/scripts/pi/rxbench.c -lbladeRF`, then
`sudo apt-get install -y python3-numpy && python3 -m venv --system-site-packages ~/sw-venv && ~/sw-venv/bin/pip install "jsonschema>=4.20" "paho-mqtt>=2.0"`.

## bladeRF FPGA image (needed once per host)
The Debian `bladerf-fpga-hosted*` packages do not contain the FPGA image: their install script downloads it, and that
needs root. Without it `bladeRF-cli -e info` says "FPGA not loaded" and nothing streams. Without sudo: `apt-get download
bladerf-fpga-hostedxa9` (use xa4 for the 49 KLE board), read `UPSTREAM` and `SHA256SUM` from the package's `postinst`
(`dpkg-deb -e`), fetch that URL, check the checksum, and copy the file to `~/.config/Nuand/bladeRF/`. libbladeRF finds it there
and loads it into the FPGA on each open (volatile). Do the download on a host you trust; it is an external fetch.
Compare the checksum before using the file. With root instead: `sudo apt-get install bladerf-fpga-hostedxa9`.
The SDR adapter's `soapy` source also needs the Python binding: `sudo apt-get install -y python3-soapysdr` (a venv without
`--system-site-packages` will not see it).
Measured 2026-12-14: version 0.14.0, board xA9 (301 KLE). Known problem with this combination: the stream carries 4x the
requested sample rate (see research/HARDWARE-BENCHMARKS.md, B2). Version 0.16.0 with a matching libbladeRF 2.6.0 did not show it
([INSTALL.md](INSTALL.md#radio-bladerf-receive-only)).

## Local monitor (optional, 1024x600 HDMI display)
Seen on this Pi: the display was detected at the right mode. The user reported that the black screen was caused by the
monitor's own power feed (not measured). Power the monitor separately, and check that before changing any boot setting.

The display's vendor sheet says to add `hdmi_force_hotplug`, `max_usb_current`, `hdmi_group`, `hdmi_mode`, `hdmi_cvt`
and `hdmi_drive` lines to `config.txt`. That sheet is written for older images (Buster/Bullseye, firmware video).
On a Pi 5 with Raspberry Pi OS (Bookworm/Trixie) the default video driver is KMS, which ignores the `hdmi_group`,
`hdmi_mode`, `hdmi_cvt` and `hdmi_force_hotplug` lines. Do this instead, and only as far as needed:
1. Plug the display into the micro-HDMI port next to the USB-C power socket (`HDMI-A-1`) and boot. Lite has no
   desktop, so the display shows a text console, which is enough to read the Pi's address.
2. If the picture is blank or the wrong size, read what the display reports:
   `cat /sys/class/drm/card*-HDMI-A-1/status /sys/class/drm/card*-HDMI-A-1/modes`
3. If 1024x600 is missing or the display gives no usable EDID, append (same line, space-separated, no new line) to
   `/boot/firmware/cmdline.txt`: `video=HDMI-A-1:1024x600@60D` (`D` forces a digital signal; this replaces
   `hdmi_force_hotplug` and `hdmi_drive=1`). Keep a copy of the file first.
4. Do **not** copy `max_usb_current=1`. On a Pi 5 the 27 W supply already allows full USB current; with another
   supply the setting that exists is `usb_max_current_enable=1`, which lets USB draw more than the supply
   promised and can brown the Pi out. Power the display from its own supply if it needs USB power, so that the
   bladeRF, GPS and webcam keep the USB budget.
