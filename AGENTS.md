# AGENTS.md: instructions for coding agents working on SignalWeave

## Hard rules (do not relax without an ADR and owner approval)
- **Privacy**: never add code that retains MAC/BSSID/BLE address/IMSI/IMEI/TPMS ID/plate/face data
  in production profiles, builds identity graphs, or links unknown devices to people or vehicles.
  `FORBIDDEN_KEYS` in `apps/edge/signalweave_edge/privacy.py` and the core's identifier check are
  tested invariants (`tests/test_pipeline.py`); extend, do not weaken.
- **RF is receive-only.** No transmit paths, no payload decoding of third-party communications.
- **No hardware claims.** Mark features `proven | hardware-dependent | experimental | unsupported` and
  only upgrade to `proven` with a recorded measurement in `research/HARDWARE-BENCHMARKS.md`.
- **Synthetic-first.** Lab fixtures must carry `provenance.synthetic = true`.
- **No external network calls** (telemetry, cloud APIs) by default.

## Conventions
- Python >= 3.11; `ruff` (line length 120); `pytest` under `tests/`.
- New event types and metadata keys go in `signalweave_events/privacy.py` with a test, and in
  docs/EVENT-SCHEMA.md. Envelope changes need a new schema version and a migration.
- Adapters implement `signalweave_sdk.SensorAdapter`; a failing adapter must never stop others, and
  `poll` must not block.
- Timestamps are timezone-aware UTC, RFC 3339 with `Z`. Measure intervals with `seconds_since`.
- Metadata values are never free text: give each new key a number, boolean, fixed list or label pattern.
- Add an ADR to docs/ARCHITECTURE.md for decisions that are costly to reverse.
- The dashboard writes data with `textContent` only; no external assets.

## Commands
- Setup: `uv pip install -p .venv/bin/python -e ".[mqtt,api,vision,dev]"`
- Tests: `.venv/bin/python -m pytest tests` (about 50 s). Real detector test: set `SW_TEST_MODEL`, `SW_TEST_IMAGE`.
- Lint: `.venv/bin/ruff check .`
- Dashboard in a browser: `SW_PASSWORD=... python tests/dashboard_smoke.py` against a running API (needs Playwright with
  Chromium, not in the project extras). Run after changing `static/` or API routes.
- Stacks: `BROKER_RESTART=1 tests/compose_smoke.sh`, `tests/compose_secure_smoke.sh`,
  `tests/compose_profiles_smoke.sh` (podman). Run them after changing transport, spool, core ingest or compose files.

## Known limitations
- Containers verified only with rootless podman on amd64. Delivery design is ADR-0002.
- On Ubuntu, brokers cannot be stopped without the AppArmor override in docs/DEPLOYMENT.md.
- research/EXISTING-PROJECTS.md: only licence and last activity are checked upstream.
