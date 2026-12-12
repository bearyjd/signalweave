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
