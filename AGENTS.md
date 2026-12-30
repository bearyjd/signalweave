# AGENTS.md: instructions for coding agents working on SignalWeave

**[North Star v1.4](docs/NORTH-STAR.md)** governs product priorities and acceptance.

## Assignment for correlation, visualization and optional plugins

SignalWeave is the independent **correlation and visualization** layer for finding
patterns in people and selectors — including bounded, inspectable associations between
device selectors and person or vehicle observations — serving macro analysts who extract
meaning over time and tactical analysts who ask “Was I followed today?”. Optional plugins are raw data
feeds maintained separately in the owner's
[signalweave-plugin-mobile-bt-tpms](https://git.grepon.cc/barbed2369/signalweave-plugin-mobile-bt-tpms)
repository on `git.grepon.cc`; the separate video/appearance workflow is another raw
feed. Agents may work on correlation and visualization of accepted events in this
checkout, and may implement the IMSI/IMEI grabber, Bluetooth MAC, Wi-Fi MAC and TPMS
plugins in the owner's repository. Plugin implementations, dependencies and releases
stay there; the SDK, event contract, host adapters and visualization layer stay here and
work independently of plugin releases. When a plugin needs a new registered event type or
metadata key, add it here with a test and update docs/EVENT-SCHEMA.md. Use the documented
event contract and synthetic fixtures for analysis tests. See
[the ownership agreement](docs/CORRELATION-BOUNDARY.md).

**Model split:** keep the main repository's analysis work synthetic-data friendly and
verifiable for **censored models** — accepted events and synthetic fixtures only, with no
plugin checkout, live receiver, hardware, raw capture or external network needed. Plugin
repositories do the heavy lifting (receivers, hardware I/O, decoding, capture parsing and
releases) and are handled by **uncensored models**.

## Hard rules (do not relax without an ADR and owner approval)
- **Privacy**: never add code that retains MAC/BSSID/BLE address/IMSI/IMEI/TPMS ID/plate/face data
  in production profiles, builds persistent identity graphs, or claims a selector proves a person's or
  vehicle's identity. The owner-approved exception in North Star §7 and
  [ADR-0058](docs/ARCHITECTURE.md#adr-0058) explicitly permits bounded, inspectable associations
  between accepted selector observations and person or vehicle observations over time and space:
  report a review-window probability with lineage, uncertainty, gaps and alternatives, without a
  persistent person/vehicle ID or transitive identity graph. Lab identifier events can support these
  associations; production profiles drop raw identifiers unless an approved minimized projection exists.
  The identifier check in `packages/event-schema/signalweave_events/privacy.py` is a tested
  invariant (`tests/test_pipeline.py`); extend, do not weaken.
- **RF acquisition is receive-only.** No decoding third-party communications. ADR-0052 permits
  only a separate, default-off, admin-armed mode for authorized applications under North Star §8.
  Never transmit during development, testing or deployment setup.
- **No hardware claims.** Mark features `proven | hardware-dependent | experimental | unsupported` and
  only upgrade to `proven` with a recorded measurement in `research/HARDWARE-BENCHMARKS.md`.
- **Synthetic-first.** Lab fixtures must carry `provenance.synthetic = true`.
- **No external network calls** (telemetry, cloud APIs) by default.

## Conventions
- Python >= 3.11; `ruff` (line length 120); `pytest` under `tests/`.
- New event types and metadata keys go in `signalweave_events/privacy.py` with a test, and in
  docs/EVENT-SCHEMA.md. Envelope changes need a new schema version and a migration.
- An older core refuses an event with a type or metadata key it does not know: upgrade the server before the nodes.
- Adapters implement `signalweave_sdk.SensorAdapter`; a failing adapter must never stop others, and
  `poll` must not block.
- Timestamps are timezone-aware UTC, RFC 3339 with `Z`. Measure intervals with `seconds_since`.
- Metadata values are never free text: give each new key a number, boolean, fixed list or label pattern.
- Add an ADR to docs/ARCHITECTURE.md for decisions that are costly to reverse.
- The dashboard writes data with `textContent` only; no external assets.

## Commands
- Server setup: `python scripts/signalweave_init.py` (`--check` is a read-only preflight, `--json` for machines; docs/DEPLOYMENT.md).
- Setup: `uv pip install -p .venv/bin/python -e ".[mqtt,api,vision,dev]"`
- Tests: `.venv/bin/python -m pytest tests` (slow: tens of minutes; CI runs it in four parts, `SW_TEST_PART=0/4`). Real detector test: set `SW_TEST_MODEL`, `SW_TEST_IMAGE`.
- Synthetic Multi-INT fusion review (offline, no plugin checkout, hardware or network): `.venv/bin/python scripts/multi_int_fusion.py --out /tmp/signalweave-fusion` and `--verify /tmp/signalweave-fusion`; focused tests: `.venv/bin/python -m pytest -q tests/test_multi_int_fusion.py` (docs/MULTI-INT-FUSION.md). Run it after changing host correlation, identifier privacy or the workflow.
- Whole suite on PostgreSQL (experimental): `SW_TEST_DB=postgresql://user:pw@host:port/postgres .venv/bin/python -m pytest tests` (account may
  create databases), or `SUITE=1 tests/postgres_run.sh`, which starts a server in podman; `scripts/soak_backends.py` with `SW_SOAK_PG` compares both backends over a year.
- Lint: `.venv/bin/ruff check .`
- Dashboard in a browser: `SW_PASSWORD=... python tests/dashboard_smoke.py` against a running API (needs Playwright with
  Chromium, not in the project extras). Run after changing `static/` or API routes. `SW_VIEWER_USER` and
  `SW_VIEWER_PASSWORD` (a viewer account) add the sign-out handover check, `SW_OPERATOR_USER` and `SW_OPERATOR_PASSWORD` the operator's view; `SW_IGNORE_TLS=1` accepts a private CA.
  The data must include vehicle arrivals or the run fails; `SW_EXPECT_ARRIVALS=0`, for a server where none are
  expected, reports those checks as not run. `SW_MASKED_ZONE` names a zone the one camera masks (the editor check
  that it never shows; else not run). Needs one camera with zones, or the editor checks fail. Restart the API between batches of about 10 runs (login limit).
  `python tests/dashboard_states.py` (no server needed; `SW_CORE_PYTHON` if Playwright is in another environment) checks a new, a
  simulated and a real-marked install, one with gaps and one whose camera failed (names of kinds as arguments run only those). Plain names for new event types, bands and audit actions go in `static/names.js` (tested).
- The CI workflow runs on GitHub (bearyjd/signalweave); its lint, test and image steps run locally with `scripts/ci_local.sh` (`PLATFORMS=amd64` skips arm64, `PLATFORMS=""` skips
  image builds, `AUDIT=1` needs network); see docs/RELEASING.md.
- Mutation check of the modules in the script's `TARGETS`: `.venv/bin/python scripts/mutants_new_modules.py [target ...]` (about 10 min for all on a busy
  machine; `--list`, `--show KEY`, `--original-tests`). Exit 1 if a mutant survives that the script does not explain; a new module goes in
  `TARGETS`, a survivor that is behaviour gets a test (`tests/test_gaps_*.py`), one that is not goes in `EQUIVALENT` with the reason.
- Recovery drills (temporary files, no containers): `.venv/bin/python scripts/recovery_drills.py`. Run after changing core ingest, the
  storage error classes, the spool or `core_snapshot.py`; exit 1 if an acknowledged event is missing. A `KNOWN` line is a failure not fixed yet.
- Partial delete timing against an older core, and equal results: `python scripts/bench_delete.py` (synthetic, at most 90 days, needs git; `--costs`
  adds the cost per index and trigger). Run it after changing `delete_events`, `apply_retention`, the rollup triggers or an index on `events`.
- Saved alerts timing: `python scripts/bench_alerts.py --db <a throwaway simulated database>` (it replaces the rules while it runs). Run it
  after changing `alertrules.py`, `problems.py` or what the Overview loads.
- One-year summary timing: `.venv/bin/python scripts/bench_summary.py --days 365` (synthetic; run it on an idle machine).
- SDR diagnostic on a host with a radio and SoapySDR, receive-only, prints no samples:
  `PYTHONPATH=packages/event-schema:packages/plugin-sdk:adapters/sdr python scripts/sdr_rate_check.py`.
- Install or update a real node: `python3 scripts/pi_deploy.py --host user@<pi> --node <id>` (docs/INSTALL.md; `check`, `status`, `logs`,
  `sensor`, `rollback`, `remove`). After changing it or `pi_install.py`, run the guide's steps on a Pi: the tests use a stand-in for systemd.
- Pi quick start, end to end (server here, edge on the Pi, about 45 min): `python scripts/pi_quickstart.py --host user@<pi>`
  (`--dry-run` prints the commands; `--sdr sim` without a radio; `--camera /dev/video0 --camera-model <model on the Pi>`
  adds the real webcam, with no preview, and needs OpenCV and onnxruntime on the Pi via `--pi-pythonpath`). Uses ports 28301/28311 and the `sw-int-srv` project.
- Stacks: `BROKER_RESTART=1 tests/compose_smoke.sh`, `tests/compose_secure_smoke.sh`,
  `tests/compose_profiles_smoke.sh` (podman). Run them after changing transport, spool, core ingest or compose files.
- Two-host split (server and edge as separate projects): `tests/two_host_run.sh` (all six) or
  `tests/two_host_run.sh tests/two_host/<scenario>.sh`. It builds `signalweave:local` from this tree first; the scripts in
  `tests/two_host/` never build, so run directly they test whatever image carries that tag. Files starting with `_` are
  skipped. (podman, about 2 to 5 minutes each, use the ports 28101-28123; each cleans up its own `sw2h-` resources). Run them one at a time: five of them at once on one machine has tripped timing thresholds (a slow restart, a backlog of 8 against a limit of 5) that pass alone. Run after changing the broker config, transport, spool, core ingest or secrets.
- Restart reconciliation: `RESTARTS=20 tests/two_host/edge_restart.sh` (one of the six) restarts the edge that many times and accounts for
  every event by id: spooled, what core answered, stored, rejected. The edge spool keeps core's answer in its `outcome` column.
- Events of an installed node reconciled by id (experimental, SQLite core; run where the server's containers run):
  `python scripts/pi_reconcile.py --host user@<pi> --node <node> --container <core container> window --hours 24` (`watch` is
  also read-only; `restarts` restarts the node's service).
- Spool write rate and journal size on a node's disk (synthetic events, its own directory; adds load to the node):
  `ssh user@<pi> 'python3 -B - --release ~/.local/share/signalweave/<node>/current' < scripts/bench_spool.py`.
- SQLite WAL-reset check of any image or Python: `python scripts/sqlite_wal_race.py [seconds]` (docs/RELEASING.md).
- Pi hardware run (unattended, from the workstation over SSH): `python scripts/pi_overnight.py --host user@<pi>` (about 5.5 h;
  `--quick` rehearses it in about 10 min). Receive-only; records measurements to `research/overnight/<run id>/` and never edits
  the benchmark log. Uses ports 28201/28211 and the `sw-pio-srv` compose project. Needs `scripts/pi/rxbench.c` built on the Pi
  (`gcc -O2 -o ~/overnight/bin/rxbench rxbench.c -lbladeRF`) and a venv at `~/sw-venv`; see docs/PI-CHECKLIST.md.
- Container backend for plugins: `tests/container_backend_smoke.sh` (podman; builds `signalweave:plugincont`, needs the
  Dockerfile's base layers cached; run with PYTHONPATH set to the packages) after changing the container code in `isolated.py`.
- Server backup, upgrade, rollback and restore: `tests/server_upkeep_smoke.sh` (podman, about 10 minutes, ports 28701/28702, builds and
  removes `signalweave:upkeep-smoke-*`). Run it after changing `scripts/server_upkeep.py`, `core_snapshot.py`, `storage.py`, the image or the
  compose file. Never test `scripts/server_upkeep.py` on a real install: it stops the server.
- The helper on the server (ADR-0043): `tests/server_helper_smoke.sh` (podman, no sudo, about 2.5 hours, publishes no port; `LONG=60` saves one of them). Run it after changing `scripts/server_helper.py`, or
  what `scripts/server_upkeep.py` does with containers or its journal. It makes one container with systemd and podman in it and cuts its power. With stand-ins, at every step: `SW_ALL_CUTS=1 pytest tests/test_server_power_cuts.py` (11 to 16 minutes).
- Without internet, for real: `tests/offline_smoke.sh` (podman, no sudo, about 5 minutes; needs a clean commit, slirp4netns, nft and `PY=` with venv).
  Makes three bundles from the last commit (downloads), then installs, updates, goes back and restores in a network namespace that counts what tries to
  leave; own podman stores in `TMPDIR` (5 GB), no port of the machine. Run it after changing the bundle, `--bundle`, or what a start may download.
- With a real Home Assistant (podman, no sudo; pulls 2.6 GB into a store of its own below `TMPDIR`): `.venv/bin/python tests/homeassistant_smoke.py` (about 27 minutes, `--no-wait` about 11;
  ports 28511-28513). It takes the examples from docs/ALERTS.md and docs/DEPLOYMENT.md. Run it after changing those, `delivery.py`, `homeassistant.py` or the broker's configuration, and with a new Home Assistant (`HA_IMAGE`).
- Isolated plugins: `tests/container_plugin_smoke.sh` and, for the full TLS stack, `tests/compose_plugin_smoke.sh`
  (podman, ports 28401/28402). Run them after changing `signalweave_sdk/sandbox.py`, `child.py`, `isolated.py` or the image.

## Known limitations
- Containers verified only on amd64: rootless podman, and Docker in CI for the compose and plugin smoke tests. Delivery design is ADR-0002.
- On Ubuntu, brokers cannot be stopped without the AppArmor override in docs/DEPLOYMENT.md.
- research/EXISTING-PROJECTS.md: only licence and last activity are checked upstream.
- The arm64 image has been built and run only in GitHub CI (natively in the `arm64` job, under QEMU in `image`), never here or on a Pi.
- SDR (experimental): with its original FPGA image (0.14.0, firmware 2.6.0) the bladeRF tried padded its stream with held
  sample blocks and every measurement through SoapySDR was flagged `overflow`. With a matched stack (FPGA 0.16.0, libbladeRF
  2.6.0, rebuilt SoapyBladeRF) short checks saw neither up to 20 MSPS; 30 MSPS failed with overflow; no cold boot or
  calibrated reference. `poll` does not wait for the radio (a worker thread reads it), but a driver call that never returns
  cannot be interrupted: the sensor turns degraded, then failed, until the call returns or the edge is restarted.
- Stock Raspberry Pi OS has no Landlock, so isolated plugins refuse to start there with the default backend.
  `backend = "container"` (ADR-0014, experimental) is the alternative: tested on amd64 podman only, never on arm64, a Pi or a
  kernel without Landlock.
- Switching a node's version from the dashboard (ADR-0037, experimental) was tested with a stand-in for systemd, and once each way on one Pi without a power cut or a reboot. Raise `STATE_FORMAT` in
  `scripts/pi_install.py` when a file of the node changes its meaning, or an older version would ignore a setting that limits collection.
- Quality flags are a closed list (docs/EVENT-SCHEMA.md): an event with any other flag is dropped.
