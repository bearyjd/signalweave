# Pi 5 bring-up checklist

Fill this in on the Pi. Stop at the first failure and write it down. A feature becomes `proven` only when
its result is in research/HARDWARE-BENCHMARKS.md (test IDs B1-B10 are defined there). Order and reasons:
docs/HARDWARE.md. Everything is receive-only; nothing here transmits.

Start with `python scripts/pi_preflight.py` and paste the table into the first row of the results log.
It only lists what is present; it opens no camera and starts no radio.

| Step | Do | Pass when | Done | Result (paste into the log) |
|---|---|---|---|---|
| 0 | Run `scripts/pi_preflight.py`; note OS, kernel, firmware, power supply, cooling | Table saved | [ ] | |
| 1 (B9) | Boot on the 27 W supply; `vcgencmd get_throttled` at idle, then again after 30 min of load | `0x0`, no throttling | [ ] | |
| 2 (B7) | Start `gpsd`; check a fix; check whether PPS reaches the host; `chronyc tracking` over 24 h | Offset and jitter recorded | [ ] | |
| 3 | Run the simulated edge on the Pi against the real broker (`tests/compose_secure_smoke.sh` style, edge only) | Events reach the dashboard, node shows as reporting | [ ] | |
| 4 (B8, B10) | Kill the broker for 2 min, restart it; pull the network cable and replug | Spool drains, no events lost | [ ] | |
| 5 (B5) | `v4l2-ctl --list-formats-ext`; set up `/dev/signalweave/cam0`; measure fps at 720p | at least 15 fps at 720p | [ ] | |
| 6 (B6) | Run the detector on **recorded clips of your own property** (never a live feed on the first run); compare 2-3 models | fps and accuracy recorded; edge or server decided | [ ] | |
| 7 | Compare the dashboard zone map with what the camera sees; add masks for anything off your property | Zones line up; masks cover neighbours | [ ] | |
| 8 (B1) | `bladeRF-cli -p`; record model, firmware and FPGA versions | Versions recorded | [ ] | |
| 9 (B2, B3) | Short receive-only runs at 1, 5, 10, 20, 30 MSPS (10 min each); count overruns; CPU and temperature | Zero overruns at the rate you advertise | [ ] | |
| 10 (B4) | Camera, GPS and SDR together for several hours | No drops, no throttling | [ ] | |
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

## Local monitor (optional, 1024x600 HDMI display)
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
