# Hardware notes

> **Nothing here has been validated on hardware.** Figures come from general knowledge and must be
> verified against vendor docs and measured; see research/HARDWARE-BENCHMARKS.md for the test plan.

| Item | Concern to verify | Plan |
|---|---|---|
| Raspberry Pi 5 (64-bit OS) | USB 3 bandwidth shared across ports?; USB power budget with bladeRF + webcam + GPS; thermal throttling under sustained load; active cooling | Powered hub or official 27 W PSU; measure |
| Nuand bladeRF | Exact model (x40/x115, 2.0 micro xA4/xA9) determines USB 3 requirement, FPGA image, max sample rate; firmware version; udev rules | `bladeRF-cli -p`, `-e version`; record in benchmarks |
| Sustained sample rate on Pi 5 | USB 3 host controller + libusb + CPU; drops/overruns | Benchmark rates 1-30 MSPS, count overruns for 10 min each |
| USB GPS (+PPS) | Many USB GPS pucks expose no PPS to the host; PPS needs a GPIO/serial DCD line | Check device; else use GPS for location only and NTP/chrony for time |
| USB webcam (V4L2) | Pixel formats (MJPEG vs YUYV), USB bandwidth, low-light, stable `/dev/v4l/by-id` | `v4l2-ctl --list-formats-ext`; udev symlinks |
| Wi-Fi/BLE onboard | Monitor mode not generally supported on onboard chip; BLE scanning exposes addresses -> lab/aggregate only | Treat as aggregate/enrolled-only |
| Storage | SD wear from SQLite writes | NVMe/SSD or log2ram + periodic sync; WAL mode |
| AI accel (Coral, Hailo, Pi AI Kit) | Driver support, model compatibility, ARM64 containers | Evaluate after CPU baseline |

## From upstream documents (checked 2026-12-11, not tested)
Sources are in research/ARM64-AND-RESOURCES.md.
- **USB power**: a Pi 5 gives its USB ports 600 mA unless the supply can deliver 5 A. A bus-powered bladeRF
  needs the 27 W supply, or its own 5 V input.
- **Page size**: Pi 5 kernels default to 16K pages, which some software does not handle; `kernel8.img` is the
  4K fallback.
- **Coral**: Frigate no longer recommends it for new installs and `pycoral` is archived. Prefer Hailo if an
  accelerator is needed.

## Future sensors (evaluate, not committed)
RTL-SDR (cheap, 8-bit, ~2.4 MSPS stable), extra bladeRFs, external Wi-Fi adapters (lab), PoE/RTSP cameras
(preferred over USB for placement), mmWave presence (e.g. LD2410-class), thermal (MLX90640-class),
contact sensors via Zigbee/HA, weather stations, non-speech acoustic classifiers (privacy review first).

## GPS necessity for fixed nodes
Position is static config; GPS is only worthwhile for time. With a good LAN NTP source plus chrony,
millisecond accuracy is enough for activity analytics. GPS+PPS matters mainly for multi-node RF timing
experiments (microsecond-level) and for nodes that run offline for long periods.

## Stable device naming
Use udev rules keyed on vendor/product/serial (`infrastructure/udev/`): `/dev/signalweave/gps0`,
`/dev/signalweave/cam0`. Rules are placeholders until real device IDs are captured.

## Bring-up order (suggested)
Stop at the first failure and record it in research/HARDWARE-BENCHMARKS.md. Nothing is `proven` until its
result is logged there. Everything stays receive-only; do not start a camera or radio capture before the
site questions in docs/PRIVACY.md are settled for that place.

1. **Power and thermal (B9)**: boot the Pi 5 on the 27 W supply, check `vcgencmd get_throttled` at idle.
2. **GPS (B7)**: `gpsd` fix, whether PPS reaches the host, chrony offset over 24 h. Gives a trustworthy clock.
3. **Edge on the Pi, no sensors**: run the simulated adapters through the real broker; confirm spool and
   delivery (B8, B10), and that the server's dashboard shows the node.
4. **Webcam (B5)**: formats and fps, stable `/dev/signalweave/cam0`, then the real detector (B6) on recorded
   test clips of your own property. Check the zone map in the dashboard against what the camera sees.
5. **bladeRF (B1-B3)**: identify, then short receive-only runs at rising sample rates, counting overruns.
6. **All together (B4)**: camera, GPS and SDR at once for several hours; then pull a USB device and kill the
   broker (B10).

A fill-in version of this order, with pass criteria, is in docs/PI-CHECKLIST.md; `scripts/pi_preflight.py` collects the starting facts without opening any device.
