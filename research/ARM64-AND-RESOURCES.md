# ARM64, containers and stated requirements

> **Date checked: 2026-12-11.** Companion to [EXISTING-PROJECTS.md](EXISTING-PROJECTS.md). Target: Raspberry Pi 5,
> 64-bit Linux. **Nothing was run on ARM hardware** and no software was downloaded or executed: this is a reading
> of upstream documents, package indexes and registry metadata only.
>
> - This is the survey as it was made. What SignalWeave has since run on a Pi 5 (edge outside containers, camera
>   detector, a bladeRF) is in [HARDWARE-BENCHMARKS.md](HARDWARE-BENCHMARKS.md). The project's arm64 image is built and run
>   in CI on an arm64 runner; it has never run on a Pi.
> - **ARM64 yes** means a source below shows an aarch64 binary, wheel or distro package, or architecture-independent
>   code. It does not mean the project works, or performs adequately, on a Pi 5.
> - **Unclear** means the point could not be opened or confirmed from a primary source. It is not a "no".
> - **None found** means no official image appeared in the sources checked. It is not proof that none exists.
> - **Not stated** means the pages opened give no RAM, CPU, USB or accelerator requirement. Not every upstream page
>   was read, and nothing is estimated.
> - "Debian" means Debian 13 (trixie) unless noted. Versions there can lag upstream.
> - `ghcr.io/v2/...` links are registry manifests and need an anonymous pull token to open.

| Project | ARM64 | Official container (arm64?) | Stated requirements | Source URL |
|---|---|---|---|---|
| libbladeRF | Yes: Debian `libbladerf2` 0.2024.05 (upstream release is 2025.10, with no Linux binaries) | None found for the library. `nuand/gnuradio-bladerf` is amd64 only, last pushed 2022-09 | No RAM/CPU stated. bladeRF 2.0 micro is "Fully bus-powered over USB 3.0", with a 5 V barrel input as alternative | [Debian](https://api.ftp-master.debian.org/madison?package=libbladerf2&text=on&s=trixie), [release](https://github.com/Nuand/bladeRF/releases/tag/2025.10), [Nuand](https://www.nuand.com/bladerf-2-0-micro/), [image](https://hub.docker.com/v2/repositories/nuand/gnuradio-bladerf/tags) |
| SoapySDR | Yes: Debian `libsoapysdr0.8`; bladeRF and RTL-SDR modules also packaged for arm64 | None found | Hardware not stated. Build needs C++ compiler and CMake | [Debian](https://api.ftp-master.debian.org/madison?package=libsoapysdr0.8+soapysdr0.8-module-bladerf+soapysdr-module-rtlsdr&text=on&s=trixie), [build guide](https://github.com/pothosware/SoapySDR/wiki/BuildGuide) |
| GNU Radio | Yes: Debian package 3.10.12 | No end-user image found. `gnuradio/ci` images are for CI; the `debian-13-3.10` tag is amd64 only, some GR4 CI images are multi-arch | Not stated | [Debian](https://api.ftp-master.debian.org/madison?package=gnuradio&text=on&s=trixie), [CI images](https://github.com/gnuradio/gnuradio-docker) |
| SDRangel | Yes: release 8.3.0 has an arm64 `.deb` for Ubuntu 26.04 only; Debian testing (not stable) has 8.2.0; or build from source | Unclear. Upstream documents building its Docker files. `sdrangel/sdrangelsrv` on Docker Hub is arm64 but last pushed 2023-12, publisher not confirmed | "OpenGL 3.0+" (GUI). No RAM/CPU stated | [release](https://github.com/f4exb/sdrangel/releases/tag/v8.3.0), [Debian](https://api.ftp-master.debian.org/madison?package=sdrangel&text=on), [README](https://github.com/f4exb/sdrangel), [image](https://hub.docker.com/v2/repositories/sdrangel/sdrangelsrv/tags) |
| gpsd | Yes: Debian package | None found | Not stated | [Debian](https://api.ftp-master.debian.org/madison?package=gpsd&text=on&s=trixie), [gpsd.io](https://gpsd.io/) |
| chrony | Yes: Debian package | None found | Not stated | [Debian](https://api.ftp-master.debian.org/madison?package=chrony&text=on&s=trixie), [site](https://chrony-project.org/) |
| OpenCV | Yes: aarch64 wheels (`opencv-python-headless`) and Debian `python3-opencv` | None found | Not stated | [PyPI](https://pypi.org/pypi/opencv-python-headless/json), [Debian](https://api.ftp-master.debian.org/madison?package=python3-opencv&text=on&s=trixie) |
| Frigate | Yes: official arm64 image | Yes: `ghcr.io/blakeblackshear/frigate:stable` (amd64 and arm64); also `:stable-standard-arm64` | Minimum 4 GB RAM (basic, with a dedicated detector), 8 GB with enrichments, 16 GB recommended for 8+ cameras. Planning page says CPU needs AVX + AVX2 (see below). Pi 5 detectors: Hailo-8/8L, MemryX MX3 (community supported) | [manifest](https://ghcr.io/v2/blakeblackshear/frigate/manifests/stable), [planning](https://docs.frigate.video/frigate/planning_setup), [hardware](https://docs.frigate.video/frigate/hardware), [install](https://docs.frigate.video/frigate/installation) |
| FFmpeg | Yes: Debian package; Raspberry Pi archive ships its own `+rpt1` build. Upstream releases source only | None found | Not stated | [download](https://ffmpeg.org/download.html), [Debian](https://api.ftp-master.debian.org/madison?package=ffmpeg&text=on&s=trixie), [RPi index](http://archive.raspberrypi.com/debian/dists/trixie/main/binary-arm64/Packages.gz) |
| GStreamer | Yes: Debian packages; upstream defers to distributions on Linux | None found | Not stated | [download](https://gstreamer.freedesktop.org/download/), [Debian](https://api.ftp-master.debian.org/madison?package=libgstreamer1.0-0+gstreamer1.0-plugins-good&text=on&s=trixie) |
| ONNX Runtime | Yes: official `linux-aarch64` archive, `manylinux_2_28_aarch64` wheels (Python 3.11+), Debian package | No general CPU image found. Upstream Dockerfile builds for aarch64 | No RAM/CPU stated. Needs `en_US.UTF-8` locale | [release](https://github.com/microsoft/onnxruntime/releases/tag/v1.32.0), [PyPI](https://pypi.org/pypi/onnxruntime/json), [Dockerfiles](https://github.com/microsoft/onnxruntime/tree/main/dockerfiles), [install](https://onnxruntime.ai/docs/install/) |
| TensorFlow Lite / LiteRT | Yes: `ai-edge-litert` aarch64 wheels | None found (Docker is documented for building only) | Hardware not stated. Raspberry Pi NPU support marked "coming soon" | [PyPI](https://pypi.org/pypi/ai-edge-litert/json), [repo](https://github.com/google-ai-edge/LiteRT) |
| Ultralytics YOLO | Yes: pure-Python wheel and arm64 image | Yes: `ultralytics/ultralytics:latest-arm64` (`latest` is amd64) | No RAM/CPU minimum stated. Guide tested on Pi 4 and 5 with Bookworm; LiteRT export not supported on the Pi | [Pi guide](https://docs.ultralytics.com/guides/raspberry-pi/), [image](https://hub.docker.com/v2/repositories/ultralytics/ultralytics/tags/latest-arm64), [PyPI](https://pypi.org/pypi/ultralytics/json) |
| BlueZ | Yes: Debian package; Raspberry Pi archive ships its own `+rpt2` build | None found | Hardware not stated. Mesh feature needs kernel 4.9+ | [Debian](https://api.ftp-master.debian.org/madison?package=bluez&text=on&s=trixie), [README](https://github.com/bluez/bluez), [RPi index](http://archive.raspberrypi.com/debian/dists/trixie/main/binary-arm64/Packages.gz) |
| Linux wireless (nl80211, iw) | Yes: Debian `iw` package (nl80211 is part of the kernel). Monitor mode per adapter: unclear | None found | Hardware not stated. `iw` needs libnl | [Debian](https://api.ftp-master.debian.org/madison?package=iw&text=on&s=trixie), [iw docs](https://wireless.docs.kernel.org/en/latest/en/users/documentation/iw.html) |
| Home Assistant | Yes: Home Assistant OS image for Pi 5, and arm64 container | Yes: `ghcr.io/home-assistant/home-assistant:stable` (amd64 and arm64) | OS on a Pi: at least 2 GB RAM and a 32 GB card. Container: RAM/CPU not stated; Docker Engine 23.0.0+ | [OS on Pi](https://www.home-assistant.io/installation/raspberrypi/), [Container on Pi](https://www.home-assistant.io/installation/raspberrypi-other/), [manifest](https://ghcr.io/v2/home-assistant/home-assistant/manifests/stable) |
| Mosquitto | Yes: Debian package and arm64 image | Yes: `eclipse-mosquitto` (Docker Official Image; arm64v8) | Not stated ("suitable for use on all devices from low power single board computers to full servers") | [site](https://mosquitto.org/), [image](https://hub.docker.com/v2/repositories/library/eclipse-mosquitto/tags), [Debian](https://api.ftp-master.debian.org/madison?package=mosquitto&text=on&s=trixie) |
| Node-RED | Yes: arm64 image; install script for Raspberry Pi | Yes: `nodered/node-red` (arm64) | RAM minimum not stated. Package requires Node.js 22.9+; Pi page suggests `--max-old-space-size=256` | [Docker](https://nodered.org/docs/getting-started/docker), [Pi](https://nodered.org/docs/getting-started/raspberrypi), [npm](https://registry.npmjs.org/node-red/latest) |
| PostgreSQL | Yes: Debian `postgresql-17` package and arm64 image | Yes: `postgres` (Docker Official Image; arm64v8) | Hardware not stated | [Debian](https://api.ftp-master.debian.org/madison?package=postgresql-17&text=on&s=trixie), [image](https://hub.docker.com/v2/repositories/library/postgres/tags), [requirements](https://www.postgresql.org/docs/current/install-requirements.html) |
| TimescaleDB | Yes: arm64 images and Debian `postgresql-17-timescaledb` | Yes: `timescale/timescaledb` and `timescale/timescaledb-ha` (both have arm64) | "8GB RAM recommended" (upstream quick start) | [repo](https://github.com/timescale/timescaledb), [image](https://hub.docker.com/v2/repositories/timescale/timescaledb/tags), [HA image](https://hub.docker.com/v2/repositories/timescale/timescaledb-ha/tags/pg18), [Debian](https://api.ftp-master.debian.org/madison?package=postgresql-17-timescaledb&text=on&s=trixie) |
| SQLite | Yes: Debian package | None found | Library generally under 1 MB; RAM not stated | [footprint](https://www.sqlite.org/footprint.html), [Debian](https://api.ftp-master.debian.org/madison?package=sqlite3&text=on&s=trixie) |
| FastAPI | Yes: pure-Python wheel; `pydantic-core` has aarch64 wheels | No (upstream's former image is deprecated; docs say build from the `python` image, which has arm64) | Hardware not stated. Python 3.11+ | [Docker docs](https://fastapi.tiangolo.com/deployment/docker/), [PyPI](https://pypi.org/pypi/fastapi/json), [pydantic-core](https://pypi.org/pypi/pydantic-core/json) |
| React / TypeScript | Yes: React is plain JavaScript; TypeScript 7.0 publishes a `linux-arm64` binary package | None found (build with a `node` image, which has arm64) | Hardware not stated. TypeScript package requires Node.js 16.20+ | [React npm](https://registry.npmjs.org/react/latest), [TS npm](https://registry.npmjs.org/typescript/latest), [TS arm64](https://registry.npmjs.org/@typescript/typescript-linux-arm64/latest), [node image](https://hub.docker.com/v2/repositories/library/node/tags) |
| Plotly | Yes: browser JavaScript with no CPU restriction in the package | None found | Hardware not stated. `plotly.js` 4.3.1 declares Node.js 22+ | [npm](https://registry.npmjs.org/plotly.js/latest) |
| Grafana | Yes: arm64 image | Yes: `grafana/grafana` (arm64) | Minimum recommended 512 MB memory, 1 CPU core | [install](https://grafana.com/docs/grafana/latest/setup-grafana/installation/), [image](https://hub.docker.com/v2/repositories/grafana/grafana/tags) |
| Prometheus | Yes: official `linux-arm64` binaries, Debian package | Yes: `prom/prometheus` (arm64) | Not stated | [release](https://github.com/prometheus/prometheus/releases/tag/v3.16.0), [image](https://hub.docker.com/v2/repositories/prom/prometheus/tags), [install](https://prometheus.io/docs/prometheus/latest/installation/) |
| OpenTelemetry (Python) | Yes: pure-Python wheels | None found for the library (the Collector is a separate product) | Hardware not stated. Python 3.10+ | [PyPI](https://pypi.org/pypi/opentelemetry-sdk/json), [repo](https://github.com/open-telemetry/opentelemetry-python) |
| paho-mqtt | Yes: pure-Python wheel, Debian package | None found | Hardware not stated. Python 3.9+ | [PyPI](https://pypi.org/pypi/paho-mqtt/json), [Debian](https://api.ftp-master.debian.org/madison?package=python3-paho-mqtt&text=on&s=trixie) |

## Findings that affect the survey's recommendations

No recommendation (embed, wrap, separate, avoid) needs to be reversed on this evidence. These change the conditions:

1. **Do not plan around Coral.** Frigate says Coral "is no longer recommended for new Frigate installations" outside
   very low-power or constrained setups, and the `pycoral` repository was archived on 2025-07-03. This affects the
   Coral mentions in the Frigate and LiteRT rows.
   ([Frigate hardware](https://docs.frigate.video/frigate/hardware), [pycoral](https://github.com/google-coral/pycoral))
2. **Frigate on a Pi 5 needs an accelerator budgeted, and has caveats.**
   - Upstream advises against Arm64 CPU inference through OpenVINO ("generally not recommended").
   - With Hailo on Raspberry Pi OS Bookworm, the bundled driver is incompatible and must be disabled. A
     `max_desc_page_size given 16384` error is fixed with `force_desc_page_size=4096`
     ([install](https://docs.frigate.video/frigate/installation)).
   - The planning page states "Frigate requires a CPU with AVX + AVX2 instructions" without naming an architecture,
     although arm64 images are published. Reading this as x86-only guidance is our inference.
   - The video hardware-acceleration page covers Pi 3 and 4 and does not mention Pi 5
     ([page](https://docs.frigate.video/configuration/hardware_acceleration_video)).
3. **Pi 5 uses a 16K page size by default** (`kernel_2712.img`). `kernel8.img` runs on it with 4K pages
   ([kernel docs](https://www.raspberrypi.com/documentation/computers/linux_kernel.html)). Home Assistant Container
   documents that jemalloc can fail on page sizes above 4K and offers `DISABLE_JEMALLOC`; it does not name the Pi 5
   ([page](https://www.home-assistant.io/installation/raspberrypi-other/)).
4. **Pi 5 USB power.** Downstream USB gets 1.6 A only with a 5 A (25 W) capable supply, otherwise 600 mA
   ([source](https://raw.githubusercontent.com/raspberrypi/documentation/master/documentation/asciidoc/computers/raspberry-pi/power-supplies.adoc)).
   For a bus-powered bladeRF, plan on the 27 W supply or the board's 5 V input. USB 3 throughput was measured later
   (HARDWARE-BENCHMARKS.md, B2: clean up to 20 MSPS requested, samples lost at 30).
5. **TimescaleDB's "8GB RAM recommended"** is a further reason to keep it deferred (ADR-0003).
6. **Debian trixie has no stable SDRangel package and an older libbladeRF** (0.2024.05). Check that the packaged
   libbladeRF supports the firmware and FPGA image in use before relying on it.
