# Overnight plan, 2026-12-14

Written 04:10Z by the planner. Base: `main` at `de1b0d6`. No remote: branches merge locally with `--no-ff`.
Nobody answers questions tonight, so every open point below has a default and says so.

## 0. Read this first

### Clock and phases
| When (UTC) | What |
|---|---|
| now to Pi run end (about 09:00Z) | **Phase A.** Coding, `ruff`, `pytest` only (at most 2 pytest runs at once). No podman, no dashboard smoke, no contact with 192.168.1.182, no edits to `scripts/pi_overnight.py` or `scripts/pi/*`. Ports 28201/28211 and project `sw-pio-srv` are taken. |
| Pi run finished | **Phase B.** Container suites one at a time; the Pi is free. |
| 10:03Z | No new item starts. If the Pi run has not finished by then, every Phase B step is skipped and reported as not done. |

The Pi run is finished when all three hold: `research/overnight/20261214T033340Z/SUMMARY.md` exists, `pgrep -f pi_overnight.py`
prints nothing, and `podman ps -q --filter label=com.docker.compose.project=sw-pio-srv` prints nothing.

### What the phase gate means for merging (the main consequence of this plan)
GREEN needs the relevant container suites, and those run only in Phase B. Almost every code item touches core ingest, the
edge loop or the shared privacy policy, so **only W6 can merge in Phase A**. Everything else is finished and reviewed in
Phase A ("ready, suites pending") and merged in Phase B through one integration candidate (section 3). If Phase B is
skipped, those branches stay unmerged and are reported as ready but not container-tested.

`compose.secure.yml`, `infrastructure/docker/mosquitto.secure.conf` and `scripts/init_secrets.py` are read by the Pi run
from the main checkout. **No item in this plan edits them** (W7 uses a compose override file instead), so that gate
cannot be tripped by accident. If an executor finds it must edit one, it stops and reports.

Also: nothing may build or retag `signalweave:local` in Phase A (the Pi run needs the existing image and never builds).

### Rules for every executor (repeat in each brief)
- Work in your own worktree on `feature/<slug>`; never edit `AGENTS.md` or `BACKLOG.md` (W9 does); never touch
  `demo*.db`, the user's containers, images or volumes, or 192.168.1.1. New podman resources are prefixed `sw-`.
- AGENTS.md hard rules apply unchanged. `FORBIDDEN_KEYS` and the identifier check are extended only.
- New event types, metadata keys and quality flags go in `signalweave_events/privacy.py` with a test and in
  `docs/EVENT-SCHEMA.md`. No value is free text.
- Never lower a threshold or delete a test to pass. If a test encodes a contract your ADR replaces (only W5 has one, named
  below), rewrite it to assert something at least as strong and list it in your hand-off so the reviewer rules on it.
- No hardware claim without a recorded number. Words allowed: `proven | hardware-dependent | experimental | unsupported`.
- Before asking for the final review: `git merge main` into your branch (do not rebase), then `.venv/bin/ruff check .`
  and `.venv/bin/python -m pytest tests` from your worktree.
- ADRs are appended at the end of `docs/ARCHITECTURE.md`. Two branches appending there will conflict on merge; the
  resolution is always "keep both, in number order". The same goes for added rows in `docs/EVENT-SCHEMA.md`.
- Hand-off note: what changed, tests added, anything a test change replaced, what is unverified.

### ADR numbers reserved
| ADR | Item | Who writes it | Status it merges with |
|---|---|---|---|
| 0012 | W5 pipelined publishing | planner (text in section 4) | proposed; accepted only with the code |
| 0013 | W6 package hashes and image signing | W6 executor | proposed (recommendation, no code) |
| 0014 | W7 container per plugin where Landlock is missing | W7 executor | proposed (not implemented tonight) |
| 0015 | W4 stored rollups | W4 executor | accepted with the code |
| 0016 | W3 node instance identity | W3 executor | accepted with the code |

### Reviewer models
Opus: W1, W3, W4, W5 (ADR and code), W7. Sonnet: W0, W2, W6, W8, W9.

---

## 1. Findings from reading the code and the raw run files (they shape W1, W3, W5, W6, W8)

1. **The 4x anomaly, from `research/overnight/20261214T032031Z-quick/rx_*.json` and `scripts/pi/rxbench.c`.**
   `rxbench` counts `65536` samples per successful `bladerf_sync_rx` and never looks at sample values. Delivered rate /
   requested rate: 3.9994 (1 MSPS), 3.9993 (5), 3.9990 (10), 3.9988 (20), 3.0845 (30, i.e. 92.5 MSPS). No read errors, no
   gap over 50 ms. Two things follow from the numbers alone:
   - At 20 MSPS requested the radio delivered 79.98 MSPS. The AD9361 cannot sample above 61.44 MSPS, so the extra samples
     cannot be distinct ADC samples. That fits "each sample arrives four times".
   - The ceiling at 92.5 MSPS x 4 bytes = 370 MB/s is a USB 3 figure, so the bytes really cross the bus: the repetition
     happens in the radio (FPGA 0.14.0 with libbladeRF 2.5.0 and firmware 2.6.0, which libbladeRF says is newer than its
     table), not in the host library.
   - **The raw files hold no sample-level evidence.** "3 of 4 samples are repeats" comes from the earlier session's
     notes. W1 must measure the run structure on the Pi before anything is written as fact.
   - Would the adapter's SoapySDR path see it? Most likely yes: SoapyBladeRF sits on the same libbladeRF stream. It
     may also behave worse: it uses the timestamp-metadata format, and `rxbench.c` records that on this host timestamped
     reads fail and plain metadata reads return partial buffers that are always flagged. So expect, in Phase B, some mix
     of repeated samples, constant `SOAPY_SDR_OVERFLOW`, short reads or timeouts. Unknown until measured.
   - What repetition does to today's adapter: band power stays about right (mean power is unchanged); the real band is
     squeezed into the middle quarter of `bins_dbm` with weaker images beside it; the noise floor reads low; occupancy is
     wrong; only a quarter of the intended averaging happens. Decimating by the factor restores the stream exactly.
2. **Duplicate node ids (W3).** Simulator ids are `sha1(seed:sensor_id:n:time)` and `sensor_id` is `<node>-<id>`, so two
   edges with one node id and seed produce the same ids and core stores one copy (silent). With real adapters ids are
   UUIDs: nothing collides, the two streams simply merge under one node and each one's heartbeats hide the other's
   death. On the TLS broker both edges also knock each other off every few seconds (`use_username_as_clientid`).
   A restarted simulated edge re-creates the same ids on purpose (the stack tests rely on core deduping them), so any id
   salt must survive a restart.
3. **Slow link (W5).** `MqttTransport.publish` waits up to 5 s for the broker's PUBACK, and `flush` does that for up to
   500 rows inside `tick`. So throughput is one event per round trip and polling stops for the length of the flush.
4. **arm64 (W6).** `/proc/sys/fs/binfmt_misc` on this host has no `qemu-aarch64` entry and no `qemu-aarch64-static`
   is installed. An arm64 image build cannot be verified here without `sudo`. Podman 5.7.0, podman-compose 1.5.0.
5. **SoapySDR on the Pi (W1, W8).** docs/PI-CHECKLIST.md lists the installed packages: `soapysdr-module-bladerf` and
   `soapysdr-tools`, **not `python3-soapysdr`**. The Python binding is therefore probably missing, and even if present
   the venv `~/sw-venv` may not see system packages. Nobody may ssh in Phase A, so this is the first Pi step of Phase B
   (section 3, step P0), with a no-sudo fallback.
6. **Dashboard smoke.** `playwright` is not importable from `.venv` or the system Python, though Chromium builds are in
   `~/.cache/ms-playwright`. `tests/dashboard_smoke.py` also cannot talk to the TLS API (private CA). W2 adds a switch
   for that; W8 runs it with `uv run --offline --with playwright ...` and flags it if that cannot resolve offline.
7. **Quality flags are an open label today.** `privacy.py` accepts any flag matching `[a-z][a-z0-9_-]{0,31}`. Flags in
   use: `no_fix`, `uncalibrated`, `overflow`. W1 closes the list.
8. The existing suites use their own project and image names (`signalweave-smoke`, `signalweave:local`,
   `signalweave:plugintest`, `sw2h-*`). They are the repo's, not the user's; leave them as they are.

---

## 2. Items

Order of sections is the roadmap's; the schedule is in section 3.

### W1 SDR adapter and the repeated-sample anomaly
- **Branch** `feature/sdr-repeat-detect`. **Phase** A for code, B for the Pi check. **Reviewer** Opus (it closes a
  privacy-policy list). **ADR** none. **Go.**
- **Scope in.**
  1. `adapters/sdr/signalweave_adapter_sdr/spectrum.py`: a pure function
     `repeat_structure(iq) -> (factor, phase, suspect)`:
     - `same = iq[1:] == iq[:-1]`, `share = same.mean()`.
     - `share < 0.25`: `(1, 0, False)` (ordinary stream).
     - `share > 0.995`: `(1, 0, False)` (flat input: cannot tell; this keeps the existing fake-device test valid).
     - otherwise `changes = flatnonzero(~same) + 1`; `k = gcd` of the differences between the first 4096 change
       positions. Chance equalities only make a difference a multiple of `k`, so the gcd is robust. If `2 <= k <= 16`:
       `(k, changes[0] % k, False)`. If `k == 1` and `share >= 0.6`: `(1, 0, True)` (many repeats, no clean structure,
       for example a slip in the middle of a buffer). Else `(1, 0, False)`.
  2. `SpectrumAdapter.poll`, for every source (so a synthetic source can test it): keep a learned factor per band
     (start 1). Read `n * factor` samples, run `repeat_structure`. If it reports a larger factor than was assumed, read
     once more with the new factor (one retry per poll, no loop). With factor `k > 1`: `iq = iq[phase::k][:n]`, add the
     flag `rate_corrected`, quality score 0.8, log one warning per band when the factor changes, and put the factor in
     `health.resource["repeat_factor"]`. With `suspect`: do not decimate, add `rate_suspect`, score 0.5. `overflow`
     keeps score 0.5; the lowest score wins. If fewer than `8 * fft_size` samples remain after decimation, raise
     `TimeoutError` (the supervisor reports it).
  3. `SoapyIq.read`: treat `SOAPY_SDR_TIMEOUT` (-1) as "nothing yet" and keep going; add an overall deadline of
     `max(2.0, 4 * n / sample_rate + 1.0)` seconds, then `TimeoutError`. Today the loop bound allows about 77 s of
     blocking at 200 ms per empty read, which breaks "poll must not block".
  4. `packages/event-schema/signalweave_events/privacy.py`: `QUALITY_FLAGS = frozenset({"no_fix", "uncalibrated",
     "overflow", "rate_corrected", "rate_suspect"})`; `_envelope_ok` requires every flag to be in it (an unknown flag
     gives `invalid_label`). This tightens the policy; it does not touch `FORBIDDEN_KEYS`.
  5. `scripts/sdr_rate_check.py` (new, not under `scripts/pi/`): receive-only diagnostic for the Pi. For 1, 2 and
     5 MSPS at 915 MHz it reads 262144 samples through `SoapyIq`, and prints one JSON object per rate: samples returned,
     overflow seen, wall seconds, adjacent-equal share, gcd factor, phase, histogram of the first 64 run lengths. Then one
     `SpectrumAdapter.poll` on `{name: "ism_915", center_hz: 915e6, sample_rate: 2e6}` and the events' metadata and
     flags. It never prints, stores or sends a sample.
  6. Docs: `docs/EVENT-SCHEMA.md` (a "Quality flags" table with the five flags and their meaning; the sentence that the
     list is closed), `docs/PLUGIN-SDK.md` (plugins may only use listed flags), the `spectrum.py` docstring.
- **Scope out.** Explaining or fixing the anomaly in the radio (FPGA 0.15.x is an unverified download: user decision).
  Timing-based rate measurement inside `poll`. Any change to `scripts/pi/*`. A new metadata key.
- **Files.** `adapters/sdr/signalweave_adapter_sdr/spectrum.py`, `packages/event-schema/signalweave_events/privacy.py`,
  `tests/test_spectrum.py`, `tests/test_delivery_and_privacy.py` (flag policy test), `scripts/sdr_rate_check.py`,
  `docs/EVENT-SCHEMA.md`, `docs/PLUGIN-SDK.md`.
- **Acceptance tests (pytest).**
  - A test-only `RepeatingIq(inner, k, phase)` source (`np.repeat` of the inner source's samples, shifted by `phase`).
    For `k` in 2, 3, 4, 8 and two phases: the adapter's `rf.band_power` and `rf.spectrum` metadata equal those from the
    plain inner source with the same seed (exactly, or within 0.05 dB if alignment costs one sample), flags contain
    `rate_corrected`, score is 0.8, `validate_event` and `violation` pass.
  - Plain noise, a tone, and a constant stream: factor 1, no rate flag. The existing
    `test_soapy_source_only_ever_uses_the_receive_direction` passes unchanged.
  - A stream that is 4x repeated with one sample dropped mid-buffer: `rate_suspect`, score 0.5, no decimation.
  - Low-level noise quantised to 1 LSB steps (many chance equalities): factor 1, no flag.
  - Fake Soapy device that returns -1 five times then data: read succeeds; one that returns -1 forever: `TimeoutError`
    within the deadline (monkeypatch the clock; no real sleeping over 1 s).
  - Policy: an event with flag `made_up` is refused with `invalid_label` at the edge filter and in `CoreService.ingest`;
    each registered flag is accepted; every flag literal used under `adapters/` is in `QUALITY_FLAGS`.
- **Phase B check on the Pi (after step P0 makes SoapySDR importable), 15 minutes at most.**
  `ssh pi 'cd ~/signalweave && PYTHONPATH=<as in pi_overnight.PY_PATHS> ~/sw-venv/bin/python scripts/sdr_rate_check.py'`
  after syncing the branch's files (rsync, no `--delete`). Save the JSON to `research/overnight/<run>-w1/`. If the
  structure is not the clean groups assumed here, or reads only time out or overflow, the executor may make **one** fix
  with a test and re-run (30 minutes at most); otherwise the adapter stays as is and the finding is recorded.
- **Result recording.** One row in `research/HARDWARE-BENCHMARKS.md` by W0 or W8: factor, phase, share, overflow count,
  the event flags. The SDR adapter stays **experimental** whatever the outcome; `docs/ARCHITECTURE.md` may change
  "SoapySDR untried" to "tried once on a bladeRF 2.0 micro, experimental" only if events were produced.
- **Risks.** Enforcing the flag list rejects events from any third-party plugin using its own flag (intended; documented).
  The real stream may not be in aligned groups. A weak input can look repetitive (covered by the 0.25 and 0.6 limits).
- **Collisions.** `privacy.py` and `docs/EVENT-SCHEMA.md` with W2 and W3 (different places in the file).
- **Suites.** Full set in the integration candidate (the policy runs in core ingest).

### W2 Server sees push state: `node.status`
- **Branch** `feature/node-status`. **Phase** A; dashboard smoke in B. **Reviewer** Sonnet, with the checklist "numbers
  and booleans only; viewers cannot read it; the supervisor is not listed as a sensor". **ADR** none (a new event type
  needs no schema version: compatibility rule 1). **Go.**
- **Design.**
  - New event type `node.status`, sent by the edge supervisor: `sensor_id = "<node>-supervisor"`, stage `aggregate`,
    privacy class `operational`, retention `short` (capped in core's `RETENTION_CAP`), `synthetic` as for `node.command`.
  - Metadata (all optional except the two marked required):
    `remote_settings` BOOL (required: does this node take settings from the server), `commands_refused` NUM (required:
    total since the process started), `refused_bad_signature`, `refused_bad_format`, `refused_wrong_node`,
    `refused_replay` NUM, `spool_backlog` NUM, `spool_evicted` NUM, `privacy_dropped` NUM (sum of the drop counters),
    `started` BOOL (first one after a start).
  - `EdgeNode(..., status_s: float = 0.0)`: 0 means never (so the scenario runner and every existing test see the same
    events as today). `main.py` passes 300. Sent on the first tick and then every `status_s`, timed with
    `seconds_since`. Event id `sha1("<node>:status:<int(ts)>:<started>")[:32]`. It goes through the privacy filter like
    any event. No envelope change.
  - Core: `sensor_status` also excludes `node.status`. New `CoreService.node_status(now)`: per node the latest
    `node.status` metadata, its timestamp, and `stale` (older than 15 minutes on the reference clock).
  - API: `GET /api/nodes` (operator): one entry per node id seen in `events`, with the fields above or `null` where the
    node never reported ("unknown"). `node.status` joins `OPERATOR_ONLY`. `POST /api/nodes/{node}/settings` is
    unchanged except that the answer carries `"pushes": "off"` when the node's latest fresh status says so.
  - Dashboard (Admin tab): a "Nodes" table (node, last report, settings pushes on / off / unknown, refused commands,
    backlog). The pending-command text becomes specific when it can be: "this node has settings pushes switched off"
    or "node silent since ...". `textContent` only, no assets.
  - `tests/dashboard_smoke.py`: new env `SW_IGNORE_TLS=1` (`browser.new_context(ignore_https_errors=True)`), and a check
    that the Nodes table has a row. This adds checks; it removes none.
- **Scope out.** Refusing a push because the node says pushes are off (a stale report would lock an admin out). Per-node
  pages. Prometheus metrics for these counters.
- **Files.** `packages/event-schema/signalweave_events/privacy.py` (`EVENT_TYPES`, `REQUIRED`),
  `apps/edge/signalweave_edge/node.py`, `apps/edge/signalweave_edge/main.py`, `apps/core/signalweave_core/service.py`,
  `apps/api/signalweave_api/app.py`, `apps/api/signalweave_api/static/{index.html,app.js}`, `tests/test_visibility.py`,
  `tests/test_api.py`, `tests/dashboard_smoke.py`, `docs/EVENT-SCHEMA.md`, `docs/DEPLOYMENT.md` ("When a node does not
  report": the server can now tell "pushes off" from "offline").
- **Acceptance tests.**
  - A node with a key reports `remote_settings: true`; without one, `false`. After three refused commands (bad
    signature, wrong node, replay) the next status has `commands_refused == 3` and the matching breakdown.
  - The event passes `validate_event` and `violation`; `{"remote_settings": "yes"}` and an extra key are refused.
  - With `status_s=0` a two-day scenario stores exactly the events it stores on `main` (compare counts by type).
  - Core: `<node>-supervisor` is absent from `sensor_status`; `node_status` returns the latest report and marks an old
    one stale; retention is capped to `short`.
  - API: operator gets `/api/nodes`; viewer gets 403 there and never sees `node.status` in `/api/events`; a node that
    never reported has `remote_settings: null`.
  - `node --check apps/api/signalweave_api/static/app.js` passes; `grep -n innerHTML` on `static/` finds nothing new.
- **Phase B.** Dashboard smoke against a local API on a scratch database (not a container):
  `python -m signalweave_sim --days 3 --db <scratch>/w2.db`, start the API on `127.0.0.1:28321`, run the smoke. It also
  runs again inside W8 against the real stack.
- **Risks.** An older core rejects the new type (rule 4 in EVENT-SCHEMA: upgrade core first; the edge keeps running, the
  events are dropped and audited). A stolen node password can report a false status for its own node only.
- **Collisions.** `node.py`, `main.py` with W3 and W5; `service.py`, `app.py` with W3 and W4; `privacy.py` with W1, W3.
- **Suites.** Full set in the candidate; dashboard smoke.

### W3 Duplicate node ids
- **Branch** `feature/duplicate-node-ids`, **created from `feature/node-status`** once W2 has passed review (it extends
  `node.status`). **Phase** A. **Reviewer** Opus. **ADR-0016 first** (short; the executor writes it from the decisions
  below, the reviewer reads it before the code). **Go**, after W2.
- **Decisions (both halves of the roadmap's "and/or").**
  1. *Each install gets an instance number.* A random integer in `1 .. 2**31 - 1`, created once and kept in a file
     beside the spool (`SW_INSTANCE_FILE`, default `<spool path>.instance`, mode 0600, written atomically). If the file
     cannot be written the node uses a per-process number and logs a warning. It is our own node's install number, not
     a device identifier; it never leaves as text.
  2. *Ids stop depending on the node id alone.* `SimulatedAdapter` reads config `id_salt` (default empty: ids exactly as
     today, so `signalweave_sim`, fixtures and tests are unchanged). `build_adapters` sets `id_salt` to the instance
     number for adapter types starting `sim-` when the node has one. The supervisor's own ids (health, description,
     command result, status) include the instance when it is non-zero. `EdgeNode(..., instance: int = 0)`; `main.py`
     passes the real one. Because the number survives restarts, a restarted simulated edge still re-creates its own ids
     and core still dedupes them.
  3. *The node reports it.* `node.status` gains `instance` NUM and `session_takeovers` NUM.
  4. *Core detects and flags; it never refuses data.* When a `node.status` is accepted, core looks at that node's last
     12 status events in arrival order (rowid) received in the past 30 minutes. A "return" is an instance that shows up
     again after a different one. **Two or more returns mean two live installs share the node id.** (One return can be
     a late retry, and a reinstall gives A then B with none.) Core then writes one audit record `node.conflict`
     (`{"node": ...}`, at most one per node per hour) and `node_status` returns `conflict: true` while the pattern is in
     the window. `/api/nodes` shows it; the dashboard marks the node "two edges are using this node id".
  5. *The edge notices too.* `MqttTransport` handles `on_disconnect`: MQTT v5 reason 142 (session taken over) is
     counted. Three in five minutes set `problem` to "another client is using this node's account (a second edge with
     this node id, or a stolen password)", logged once. The count goes out as `session_takeovers`.
- **Scope out.** Blocking either edge. Changing the broker config. Changing how `signalweave_sim` makes ids.
- **Files.** `apps/edge/signalweave_edge/{main.py,node.py,config.py,transport.py}`, a small
  `apps/edge/signalweave_edge/instance.py`, `packages/plugin-sdk/signalweave_sdk/simulated.py`,
  `packages/event-schema/signalweave_events/privacy.py`, `apps/core/signalweave_core/service.py`,
  `apps/api/signalweave_api/app.py`, `static/app.js`, new `tests/test_duplicate_nodes.py`, `docs/ARCHITECTURE.md`
  (ADR-0016), `docs/EVENT-SCHEMA.md`, `docs/THREAT-MODEL.md` (new row T21: one node id used twice by mistake or on
  purpose), `docs/DEPLOYMENT.md`.
- **Acceptance tests.**
  - Collision today, fixed: two `EdgeNode`s with the same node id, seed and adapters but different instances, feeding
    one core for an hour of ticks: every event of both is stored (count is the sum), none is answered `duplicate`.
    The same pair with `instance=0` reproduces the silent collision (this is the regression's "before").
  - Detection: status events interleaved A,B,A,B give `conflict: true` and exactly one `node.conflict` audit record;
    A,A,B,B (reinstall) and A,B,A (one late retry) give none; the flag clears once the window has passed.
  - Restart: same instance file, restarted simulated edge, same ids as before the restart; a different file, different
    ids. An unwritable directory falls back with a warning and still runs.
  - Transport: three fake disconnects with reason 142 set the problem text once; other reasons do not.
  - Policy: `instance` and `session_takeovers` accept numbers only; `test_a_restarted_simulator_does_not_reuse_event_ids`
    and the pipeline determinism test pass unchanged.
- **Risks.** `transport.py` is also changed by W5 (callbacks: different functions; expect a small merge). Arrival order
  is used on purpose because simulated clocks make timestamps useless here; W5 does not change the two-return rule's
  safety. Detection takes up to about 15 minutes at a 5 minute status period.
- **Suites.** Full set in the candidate (ids, ingest and transport change). `tests/two_host/identity-and-acl.sh` matters
  most.

### W4 Rollups for long-range queries
- **Branch** `feature/weather-rollups`. **Phase** A. **Reviewer** Opus (privacy: deletion). **ADR-0015 first** (short).
  **Go.**
- **Decisions.**
  - One stored rollup tonight: the rain flag, which is what makes the year slow (525k rows). Table
    `rollup_weather(bucket TEXT PRIMARY KEY, observations INTEGER NOT NULL, raining INTEGER NOT NULL) WITHOUT ROWID`.
    `bucket` is the `sort_key` form of the start of a **15-minute UTC** bucket. 15 minutes because every time zone
    offset in use is a multiple of it, so local days can be rebuilt for any `tz` the summary is asked for. No node,
    sensor or other column: the rollup holds less than the events do.
  - **Maintained by SQLite triggers, not by Python**, so no present or future delete path can leave a rollup behind:
    `AFTER INSERT ON events` (only `weather.observation` with a non-null `raining`) adds to the bucket;
    `AFTER DELETE ON events` subtracts and then deletes the bucket row when `observations <= 0`. `INSERT OR IGNORE`
    duplicates fire nothing. Bucket in SQL from `ts`: `substr(ts,1,14) || printf('%02d', (CAST(substr(ts,15,2) AS
    INTEGER)/15)*15) || ':00.000000Z'`. The rule to state in the ADR and test: *a rollup row exists only while at
    least one of its source events exists, and it is removed in the same transaction as the last one.* `secure_delete`
    and the WAL truncation already cover the table (same database).
  - Backfill once: `settings` key `rollup_weather = 1`. If it is missing when `CoreService` opens, rebuild the table
    from `events` inside `BEGIN IMMEDIATE` and set the key. `CoreService.verify_rollups()` recomputes and compares (for
    tests and for an operator).
  - Query: `CoreService.rain_by_bucket(since)` returns `(bucket, observations, raining)` from the first whole bucket
    on; the part of the first bucket after `since` is read from the events as today, so the answer is exact.
    `signalweave_analytics.weather_effect` is split: a shared core that works on `{day: (observations, raining)}` and
    the existing event-list front end, so both give identical numbers. The summary route uses the bucket path; if the
    requested zone has an offset that is not a multiple of 15 minutes at any bucket, it uses the old query.
  - Measure before deciding anything more: `scripts/bench_summary.py --days 365` (builds a synthetic year in a temp
    database, times `/api/summary?days=365` five times through the test client, prints the median and the split by
    query). If camera health is then the largest part and the total is over 1.5 s, read it with `json_extract`
    (timestamp, sensor, state, started) instead of parsing whole bodies: no storage, same answers. No rollup of camera
    health or vision events tonight.
- **Scope out.** Seasonality and weather in baselines; PostgreSQL; rollups of anything that carries a zone, track or
  presence; changing retention.
- **Files.** `apps/core/signalweave_core/service.py`, `packages/analytics/signalweave_analytics/{metrics.py,__init__.py}`,
  `apps/api/signalweave_api/app.py` (summary only), new `tests/test_rollups.py`, `scripts/bench_summary.py`,
  `docs/ARCHITECTURE.md` (ADR-0015), `docs/PRIVACY.md` (one paragraph: derived rows and their lifetime).
- **Acceptance tests.**
  - Invariant, property style (seeded `random`, a few hundred steps): ingest (with duplicates, late events, all
    retention categories, observations with and without the flag), `apply_retention` at advancing clocks,
    `delete_events` with prefixes `""`, `"weather."`, `"weather.observation"`, `"vision."`, and a raw
    `DELETE FROM events` through the connection. After every step `verify_rollups()` is true and no bucket exists
    without a source event.
  - Deleting a day through `POST /api/delete` removes that day's buckets; the audit record is unchanged.
  - Summary equivalence, like the existing test: for zones UTC, `America/New_York` across a DST change,
    `Asia/Kathmandu` (+5:45) and `Australia/Lord_Howe`, and for a `since` that falls inside a bucket,
    `weather_effect` from buckets equals `weather_effect` from `core.events("weather.observation", since=...)`.
    A fixed +00:07 offset takes the fallback and still agrees.
  - An existing database without the table or key is backfilled on open and verifies; opening twice does not double.
  - `test_summary_queries_read_only_what_the_analytics_use` passes unchanged.
- **Target.** One-year summary at or under 1.5 s on this machine (3.6 s today), median of five, same synthetic year.
  Report both numbers and the split. No wall-clock assertion in pytest.
- **Risks.** A trigger on every insert costs a little on ingest (one upsert per weather observation). Trigger SQL must
  match `sort_key` exactly; the invariant test catches a mismatch. A zone with a 15-minute boundary assumption that is
  wrong falls back, it does not give a wrong answer.
- **Collisions.** `service.py` (schema block, new methods) with W2 and W3; `app.py` summary route only.
- **Suites.** Full set in the candidate (schema and ingest transaction change).

### W5 Slow-link delivery
- **Branches** `feature/adr-0012-pipelined-publishing` (ADR only, from the text in section 4) and
  `feature/pipelined-publishing` (code, branched from the ADR branch). **Phase** A for both; suites in B.
  **Reviewer** Opus for the ADR, then a fresh Opus for the code. **Go** for the ADR and the code; the merge of the code
  is decided only by the suites.
- **Merge rule (from the roadmap).** The code merges only if `tests/two_host/*.sh` (all five), `BROKER_RESTART=1
  tests/compose_smoke.sh`, `tests/compose_secure_smoke.sh` and `tests/compose_profiles_smoke.sh` all pass on it. If not,
  or if Phase B is skipped, only the ADR branch merges, status "Proposed".
- **Design** is ADR-0012 (section 4). Implementation notes for the executor:
  - `Transport` gains class attributes `pipelined = False`, `confirms_delivery = True`, and methods
    `window_free() -> int` (default 500), `in_flight() -> set[int]` (default empty), `drain_published() -> list[int]`
    (default empty). `MemoryTransport` keeps its behaviour.
  - `MqttTransport`: `pipelined = True`, `confirms_delivery = False`. `publish(topic, payload, token=None)` never
    waits: not connected raises `ConnectionError`; no room raises `Backpressure(ConnectionError)`; paho's
    `MQTT_ERR_QUEUE_SIZE` raises `Backpressure`. One `threading.RLock` guards the `mid -> (token, sent_at)` map and is
    held across `self._c.publish` and the insert, so `on_publish` cannot run before the entry exists. `on_publish`
    moves the token to the published queue and grows the window; unknown mids are ignored.
    `window_free()` is 0 while the oldest entry is older than `stall_s` (2 s). Entries older than `stale_s` (90 s) are
    dropped, counted in `stalled`, and halve the window (minimum 1). `SW_PUBLISH_WINDOW` (default 16, clamped 1..20);
    `self._c.max_queued_messages_set(2 * window)`. The 5 s `wait_for_publish` and `_unacked` go away.
  - `EdgeNode.flush()`: confirm acks; `spool.mark_published_many(transport.drain_published())`; if `window_free()` is
    0 return; read `pending(limit=free + len(in_flight), retry_after=...)`, skip rows in flight, publish up to `free`.
    For a transport that is not pipelined, mark each accepted row as today. `EdgeNode.__init__` raises `ValueError`
    when `require_ack` is false and the transport does not confirm delivery (that pair would be at-most-once).
  - `Spool.mark_published_many(seqs)`: one transaction.
  - `main.py`: after each `tick`, until the next tick is due, sleep in steps of at most 0.1 s and call `node.flush()`.
    Tick timing for sensors is unchanged.
  - `status()` adds `in_flight`, `publish_window`, `stalled`.
  - `tests/two_host/flaky-link.sh`: in the delay phase raise the wanted minimum from `0.2 * nominal` to
    `0.6 * nominal` (today's code delivers about 0.4, so the new line fails on `main` and proves the change). Print
    the measured events per second. Nothing else in the suites changes.
- **The one test whose contract is replaced.** `tests/test_mqtt_transport.py::
  test_dead_link_costs_one_wait_not_one_per_attempt` asserts "one publish is handed to the client, the rest raise".
  Rewrite it as `test_dead_link_costs_no_wait_and_at_most_one_window`: on a link that is dead but not yet noticed, 100
  publish attempts take under 0.2 s in total, at most `window` reach the client, the rest raise `ConnectionError`,
  and after the stall time nothing more is handed over until `_on_connect`. This is stricter on blocking and bounded on
  messages. The reviewer must approve it explicitly. `test_unreachable_broker_neither_blocks_startup_nor_queues_in_the_
  client` stays as it is.
- **Files.** `apps/edge/signalweave_edge/{transport.py,node.py,spool.py,main.py}`, `tests/test_mqtt_transport.py`, new
  `tests/test_pipelined_delivery.py`, `tests/two_host/flaky-link.sh` (one threshold raised, one line printed),
  `docs/ARCHITECTURE.md` (ADR-0012; one sentence in ADR-0002 pointing to it; the delivery diagram's note),
  `docs/DEPLOYMENT.md` (`SW_PUBLISH_WINDOW`).
- **Acceptance tests (pytest, no broker), using a fake pipelined transport with a controllable PUBACK delay.**
  - 1000 pending rows, no PUBACK ever: `flush` returns in under 50 ms having handed over exactly `window` rows, and a
    second `flush` hands over none.
  - A row in flight is not handed over again; `published_at` is set only after its PUBACK; a row confirmed by core
    before its PUBACK is finished and never resent.
  - Stall: with the oldest entry older than 2 s nothing new is sent; after its PUBACK sending resumes.
  - Stale: after 90 s (fake clock) the row is eligible again, `stalled` is 1, the window is halved; PUBACKs grow it back.
  - Simulated 600 ms round trip, four sensors at 1 Hz for 120 simulated seconds: delivered rate is at least 3.8
    events/s, peak backlog under 20, and **no tick takes longer than 50 ms**.
  - Random loss, duplication and reordering of publishes and acks over 2000 events: every event is in core exactly
    once and the backlog reaches 0.
  - `EdgeNode(require_ack=False, MqttTransport-like)` raises `ValueError`.
  - `MqttTransport` with a patched paho client: lock and mid mapping, `Backpressure` at the window, queue-size error,
    unknown mid ignored.
  - All existing delivery tests in `tests/test_delivery_and_privacy.py` and `tests/test_pipeline.py` pass unchanged.
- **Phase B.** The four suites above, from the code branch merged onto the then-current `main` (section 3, pass 2).
  Record the delay-phase rate in the ADR ("measured").
- **Risks.** Throttled links (queued bytes; the stall guard is the answer). A leak in window accounting would stop
  delivery (the stale rule is the answer). Thread interplay with paho. The suites have timing thresholds: a failure
  while W8 runs beside it is re-run once alone before it counts.
- **Collisions.** `node.py` (`flush`, `status`), `main.py` (loop) with W2 and W3; `transport.py` with W3.

### W6 CI and arm64
- **Branch** `feature/ci-arm64`. **Phase** A (no podman). **Reviewer** Sonnet. **ADR-0013** (recommendation only).
  **Go**; merges in Phase A (it touches no runtime code).
- **Scope in.**
  - `.github/workflows/ci.yml`: keep the four jobs. Add `tests/container_plugin_smoke.sh` and
    `tests/compose_profiles_smoke.sh` to `stack` with `ENGINE=docker`; add `timeout-minutes` per job; add a
    `concurrency` group; keep the header that it has never run. Do not invent action commit hashes (none can be
    verified offline); ADR-0013 recommends pinning them.
  - `scripts/ci_local.sh`: the same steps with local tools, in order: `ruff`, `pytest`, `node --check`, `pip-audit`
    (optional, needs network), `podman build --platform linux/amd64`, `podman build --platform linux/arm64`. The build
    steps tag `localhost/sw-ci:<arch>` and remove it afterwards; they never touch `signalweave:local`. The arm64 step
    first checks `/proc/sys/fs/binfmt_misc/qemu-aarch64` and prints the exact `sudo` step if it is missing. **The
    executor does not run the build steps** (Phase A); the orchestrator may run the amd64 one in Phase B if time allows.
  - arm64 evidence that needs no emulation and no podman: `uv pip download`/`pip download --platform
    manylinux_2_28_aarch64 --python-version 3.12 --only-binary=:all: -c infrastructure/docker/constraints.txt` for the
    image's packages into the scratchpad, recording which pinned packages have an aarch64 wheel. This fetches from PyPI
    (build tooling, not product code). Record the result in `docs/RELEASING.md` as "wheels exist", not "the image
    builds".
  - `docs/RELEASING.md`: the exact local commands; the user step for arm64 builds on this host:
    `sudo apt-get install -y qemu-user-static` then `podman build --platform linux/arm64 -f
    infrastructure/docker/Dockerfile.python .`; state plainly that the arm64 image build is **unverified**.
  - ADR-0013, proposed. Recommend: (1) hashes: generate `requirements-*.txt` with `uv pip compile --generate-hashes`
    per image flavour (base, vision) and install with `--require-hashes`, which replaces the `EXTRAS` build argument;
    (2) signing: when images are first published, sign with a cosign **key pair kept offline**, attach an SBOM, verify
    with `cosign verify --key` and a podman `policy.json` on the nodes; not keyless signing, because that depends on a
    public transparency log and an outside identity service, which conflicts with "no external network calls by
    default" and with closed networks; (3) pin GitHub actions by commit. Costs, and what stays open (T16).
- **Scope out.** Hash pinning or signing code; publishing; running CI (no remote).
- **Acceptance.** `ruff` and `pytest` unchanged and green; `bash -n scripts/ci_local.sh`; the workflow parses as YAML
  (`python -c "import yaml..."` only if PyYAML is already installed, else a careful read); the wheel table is in the doc.
- **Risks.** A workflow nobody can run stays unproven: say so in the file and the doc.
- **Suites.** None.

### W7 Plugins
- **Branch** `feature/plugin-limits-manifest`. **Phase** A for code, B for the stack test. **Reviewer** Opus.
  **ADR-0014 first** (container per plugin; proposed, not implemented).
- **Go / no-go.** W7a (ADR-0014, CPU limit, manifest): go if it starts by 07:45Z; otherwise write ADR-0014 only.
  W7b (plugin in the full stack): only if W7a is reviewed by 09:15Z. **Container per plugin: no-go tonight** (the Pi
  has no podman, installing it needs sudo, so it could not be tested where it matters).
- **W7a decisions.**
  - *CPU limit, three layers.* (1) The child lowers its own priority before importing the plugin (`os.nice(10)`), so a
    spinning plugin cannot starve the supervisor. (2) The supervisor measures the plugin's CPU time: every 5 s it sums
    `utime + stime` from `/proc/<pid>/stat` for every process whose process group is the child's, and kills the plugin
    when the average over `cpu_window_s` (default 30) exceeds `cpu_percent` (default 50, of one core). The adapter then
    fails with a fixed message and restarts under the existing `restart_after_s`. (3) seccomp also denies `setsid` and
    `setpgid`, so the plugin cannot leave the group that is measured. Optional `cpu_seconds_max` sets `RLIMIT_CPU` as
    a lifetime cap (off by default: it would kill a healthy long-running plugin). The sandbox report gains `cpu: true`
    when the priority change worked; `cpu` is **not** added to the default `require` list tonight (compatibility).
  - *Manifest.* `plugin.toml` beside the plugin's code: `name` (label), `version`, `sdk` ("1"), `entry`
    ("module:Class"), `event_types` (list, each must be registered), `requires_hardware` (bool), `devices` (paths under
    `/dev` it needs), `read_paths` (extra directories it needs), `synthetic` (bool). New
    `signalweave_sdk/manifest.py` loads and validates it (closed key set, sizes, shapes; unknown key is an error).
    Node config `manifest = "/opt/plugins/acme/plugin.toml"` on a `type = "isolated"` adapter: `entry` comes from the
    manifest; the node config still decides what is granted. Start is refused if the manifest needs a device or path
    the config does not grant, if the running plugin declares an event type the manifest lacks, or if name, version or
    sdk differ from what the plugin reports. The manifest can never widen what the config grants. No signature field
    yet (ADR-0013 and "Not yet defined" in PLUGIN-SDK.md say why).
  - *ADR-0014 content.* On kernels without Landlock (stock Raspberry Pi OS, measured) a plugin runs as its own
    container: `podman run -i --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --user
    <uid> --pids-limit 64 --memory 256m --cpus 0.5 -v <plugin dir>:/plugin:ro [--device ...] <image> python -m
    signalweave_sdk.child`, same JSON-lines protocol on stdin/stdout, same per-event checks. The supervisor must run
    on the host (as in the Pi quick start), never with a podman socket mounted into the edge container. In that mode
    the required layers are `rlimit`, `seccomp` and `container` (attested by the supervisor, which started it);
    Landlock is not required. Needs podman on the Pi (a sudo install) and an arm64 image (unverified, W6). Status
    proposed; alternatives: an Ubuntu Pi kernel (not checked), a custom kernel.
- **W7b.** New `tests/compose.plugin.yml` (an override used with `-f compose.secure.yml -f tests/compose.plugin.yml`:
  mounts `tests/plugins` read-only and a test `edge.toml` with one isolated adapter using `probe_plugin`) and
  `tests/compose_plugin_smoke.sh` (project `sw-plugin-smoke`, its own secrets directory, ports in 28401-28411): the full
  stack comes up, the plugin's events reach core with all three layers reported, a plugin in a busy-loop mode is killed
  by the CPU limit and shows as `failed`, the other adapters keep reporting. **`compose.secure.yml` itself is not
  edited.**
- **Files.** `packages/plugin-sdk/signalweave_sdk/{sandbox.py,child.py,isolated.py,manifest.py}`,
  `tests/plugins/probe_plugin.py` (a `spin` mode, a manifest file), `tests/test_isolated_plugins.py`, new
  `tests/test_plugin_manifest.py`, `tests/compose.plugin.yml`, `tests/compose_plugin_smoke.sh`, `docs/PLUGIN-SDK.md`,
  `docs/THREAT-MODEL.md` (T6), `docs/ARCHITECTURE.md` (ADR-0014; ADR-0011's "does not limit CPU use" sentence).
- **Acceptance tests.** A spinning plugin is killed within `cpu_window_s + 10` s and the adapter reports failure with
  no plugin text; a plugin using 10% is not killed; a plugin that forks a spinner is still caught; `setsid` in the
  plugin fails. Manifest: valid file loads; each bad shape, unknown key, unregistered event type and ungranted device
  is refused with a fixed message; a plugin whose reported name differs is refused. Existing isolated-plugin tests pass
  unchanged. Tests that need Landlock keep their existing skip condition.
- **Suites.** `tests/container_plugin_smoke.sh` (sandbox files changed) and, for W7b, the new one. Both in Phase B.
- **Risks.** `/proc` scanning inside a container sees only the container's processes (fine). The measurement interval
  makes short bursts invisible (documented). The seccomp addition could break a plugin library that calls `setsid`.

### W0 Record the Pi hardware run
- **Branch** `feature/pi-hardware-run-1`. **Phase** A for the parts that do not need the run's numbers, B for the rest.
  **Reviewer** Sonnet (check every number against the raw files). **Go.**
- **Phase A (an executor, in a worktree).** Draft, with no measured numbers from the unfinished run:
  - `docs/PI-CHECKLIST.md`: a step before B1 for the FPGA image (the bladeRF 2.0 micro xA9 needs `hostedxA9.rbf`;
    v0.14.0 was fetched from nuand.com into `~/.config/Nuand/bladeRF/`, checksum compared with the one in the Debian
    package's install script; the root alternative is `sudo apt-get install bladerf-fpga-hostedxa9`); `python3-soapysdr`
    in the package list as a user step; the display note (the display was detected at the right mode; a black screen
    was its own power feed, so power the monitor separately); a pointer to `scripts/pi_overnight.py`.
  - `docs/HARDWARE.md`: replace the "nothing validated" banner with what has and has not been measured; rows for the
    FPGA step, the 4x delivered-rate anomaly (with the AD9361 61.44 MSPS argument from section 1), the USB 3 ceiling of
    about 92 MSPS delivered, no Landlock.
  - Leave `TODO(run)` markers where full-run numbers go. Do not write quick-rehearsal numbers as results.
- **Phase B (orchestrator, in the main checkout, after the gate check).**
  1. Remove the W0 worktree, then `git switch feature/pi-hardware-run-1` in the main checkout (the untracked files and
     the `AGENTS.md` edit come along), `git merge main`.
  2. `git add scripts/pi_overnight.py scripts/pi tests/test_pi_overnight.py AGENTS.md` and commit. **Do not add
     `research/overnight/`**: the run directories contain the radio's serial number and the roadmap did not ask for
     them to be committed. They stay on disk, untracked; flagged for the user.
  3. Fill `research/HARDWARE-BENCHMARKS.md` from `research/overnight/20261214T033340Z/results.json` and the raw files:
     replace the "No hardware benchmarks have been run" line; one row each for B1, B2 (per rate: delivered MSPS,
     factor, read errors, gaps over 50 ms, longest gap, CPU share, peak temperature, throttle bits), B3, B8/B10, B9,
     and the soak as "partial B4". No serial number in the log. Caveats in the Notes column: the 4x factor makes
     "zero overruns at the advertised rate" **inconclusive**; B3 used synthetic input and excludes the radio read;
     B8/B10 did not include a cable pull, a USB pull or a power cycle; the soak had no camera and no GPS.
  4. Read-only facts from the Pi to complete the rows: `ssh <pi> python3 - < scripts/pi_preflight.py` (OS image: the
     2026-12-13 row says Lite, the later notes say a desktop session; correct the row to what the preflight prints),
     and `sha256sum ~/.config/Nuand/bladeRF/*.rbf`.
  5. Status changes: only where a recorded number supports it. Expected: B9 can be marked passed if the throttle value
     stayed `0x0` through the 30 minute load; the spool and delivery on the Pi can be called measured for broker
     outages; **nothing about the radio becomes `proven`**; 30 MSPS requested is recorded as losing samples.
  6. `pytest tests/test_pi_overnight.py`, ruff, review, `git switch main`, merge `--no-ff`.
- **Scope out.** Committing raw run data; trying FPGA 0.15.x; anything needing sudo.
- **Risks.** The run may end with failed stages: record them as they are. If the run is not finished by 10:03Z, only
  the Phase A draft merges, with the `TODO(run)` markers turned into "not yet recorded".

### W8 Integration: nothing to a working system
- **Branch** `feature/pi-quick-start`. **Phase** A for preparation (no Pi contact, no podman), B for the run, last.
  **Reviewer** Sonnet. **Go** if the gate opens and pass 1 (section 3) has merged W1 and W2; see fallbacks.
- **Phase A preparation.**
  - `scripts/pi_quickstart.py` (workstation side, modelled on `pi_overnight.py`'s `stack_up`/`start_edge`, but it does
    not import or edit that file): arguments `--host`, `--minutes 30`. Steps: secrets in `mktemp -d` (prefix
    `sw-int-`) with `scripts/init_secrets.py <dir> --node node-pi --host <LAN address>`; server with
    `podman-compose -p sw-int-srv -f compose.secure.yml --profile server up -d` on ports **28301** (broker, bound to
    the LAN address) and **28311** (API, 127.0.0.1), after checking both are free; an admin account through
    `podman exec -i ... python -m signalweave_api.users add admin --role admin` with a random password on stdin;
    rsync of the checked-out tree to `~/signalweave` on the Pi (no `--delete`; excludes `.git`, `.venv`, `research`,
    `demo*.db`, `secrets`); `ca.crt`, `node-pi.password` and `commands/node-pi.key` to `~/overnight/secrets` (mode
    600); the edge config to `~/overnight/int/edge.toml`; the edge started as in `start_edge` with
    `SW_COMMAND_KEY_FILE`, `SW_REMOTE_STATE=~/overnight/int/remote.json`, `SW_SPOOL_PATH=~/overnight/int/spool.db`;
    checks every 5 minutes; at the end stop the edge (by its pid), delete the secrets on the Pi, `down -v` the project,
    remove the temp directory. `--dry-run` prints every command without running any (this is what Phase A tests).
  - Edge config: `clock = "real"`, production profile; `sdr` with `source = "soapy"`, `driver = "driver=bladerf"`,
    one band `{name = "ism_915", center_hz = 915e6, sample_rate = 2e6}`, `period_s = 60`; `sim-gps`, `sim-vision`,
    `sim-weather` (synthetic, flagged as such by the adapters). No camera device, no `/dev/video*`.
  - `docs/DEPLOYMENT.md` section "Pi edge quick start" drafted with the same steps as commands a person can type,
    including what needs sudo and is therefore a one-time user step (packages).
- **Phase B run.** After P0 (SoapySDR) and the W1 check. 30 minutes. Verify, and save evidence under
  `research/overnight/<stamp>-w8/` (untracked):
  1. the node reports: `/api/nodes` has `node-pi`, fresh, `remote_settings: true`;
  2. SDR events come from the real radio: `rf.band_power` for `ism_915` with `provenance.synthetic == false` and
     adapter `spectrum`, at least 25 in 30 minutes, with their flags (expect `uncalibrated`, and `rate_corrected` if W1
     found the factor);
  3. the simulated adapters' events carry `synthetic == true`;
  4. settings pushes: switch `node-pi-wx` off and on from the API as admin; both commands reach `applied`, the sensor
     shows `disabled` then `ok`;
  5. `tests/dashboard_smoke.py` passes against `https://127.0.0.1:28311` (`SW_IGNORE_TLS=1`, no `SW_WRITE_TESTS`);
  6. no loss: every spool row marked sent is in core; backlog 0 at the end; edge RSS and CPU share noted;
     `vcgencmd get_throttled` before and after.
  Then one row in `research/HARDWARE-BENCHMARKS.md`, labelled **experimental**, and the finished quick-start section.
- **Fallbacks, in order.** SoapySDR cannot be made importable: run with `sim-sdr`, say so in the row and the doc, and
  check 2 is "not done". Playwright cannot be resolved offline: check 5 is "not done", the API checks stand. W1 or W2
  not merged: run from `main` as it is and record which checks could not be made. Gate closed: nothing runs; the draft
  doc merges marked "not yet run".
- **Risks.** The radio check and the 30 minutes leave little slack before the morning. The broker is exposed on the LAN
  address for the run (TLS, password, ACL), as in the overnight run.
- **Suites.** None of its own; it runs beside pass 2 (section 3).

### W9 Housekeeping (orchestrator, last)
- `BACKLOG.md`: tick or reword each item touched tonight with what was and was not verified; add what the night found
  (4x anomaly open, FPGA 0.15.x decision, `python3-soapysdr`, qemu for arm64 builds, raw run data with a serial number
  left untracked, router key removal still pending).
- `docs/ARCHITECTURE.md`: an ADR index table (number, title, status) above the first ADR; move "Open questions" to the
  end so ADR-0010 onward sit with the others; update the capability line and the components table to match
  `research/HARDWARE-BENCHMARKS.md` exactly.
- `AGENTS.md`: commands for whatever merged (`scripts/sdr_rate_check.py`, `scripts/bench_summary.py`,
  `scripts/ci_local.sh`, `scripts/pi_quickstart.py`, `tests/compose_plugin_smoke.sh`, `SW_IGNORE_TLS`); known
  limitations (arm64 image unverified; closed quality-flag list).
- Consistency pass: `README.md`, `ROADMAP.md`, `docs/THREAT-MODEL.md` (T6, T16, T20, T21), `docs/DEPLOYMENT.md` profile
  table, `docs/RELEASING.md`. No status word stronger than the benchmark log supports.
- A design note for PostgreSQL only if time is left; default: skip.
- Branch `feature/housekeeping-1214`, Sonnet review, ruff and pytest, merge.

---

## 3. Schedule

Up to three executors at once. Times are targets; the order matters more than the minute.

### Phase A
| Wave | Start | Items | Notes |
|---|---|---|---|
| 1 | 04:45Z | **W5** (ADR review first, about 15 min, then code), **W1**, **W2** | W5 is the longest; W1 and W2 are needed by W8 |
| 2 | as slots free, about 06:15Z | **W3** (from W2's reviewed branch), **W4**, **W6** | W6 merges to `main` as soon as it is reviewed |
| 3 | about 07:30Z | **W7a**, **W0 draft**, **W8 preparation** | W7a only if it starts by 07:45Z, else ADR-0014 alone |

Collision map (why these can run side by side): W1 touches the SDR adapter and one block of `privacy.py`; W2 touches
`node.py` tick, `main.py` construction, core queries, the API and the dashboard; W5 touches `flush`, the transport's
publish path, the spool and the main loop. W3 is stacked on W2 on purpose. W4 touches the core schema and the summary
route. W6, W0 and W8 preparation touch no runtime code. Expected small merges: `privacy.py` (W1, W2, W3),
`node.py`/`main.py` (W2, W3, W5), `transport.py` (W3, W5), `service.py` (W2, W3, W4), `docs/ARCHITECTURE.md` and
`docs/EVENT-SCHEMA.md` (appends).

If the night runs late, drop in this order: W7b, W7a code (keep ADR-0014), W6's wheel table, W4's optional camera-health
projection. Do not drop reviews.

At 08:45Z, whatever is reviewed gets `git merge main` and a pytest run so Phase B starts with clean branches.

### Phase B (starts when the gate check passes; nothing new after 10:03Z)
Two tracks. The Pi track and the container track do not share resources until W8.

| Step | Track | What | About |
|---|---|---|---|
| G | both | Gate check (three conditions in section 0). | 2 min |
| P0 | Pi | SoapySDR check: `python3 -c "import SoapySDR"`, the same with `~/sw-venv/bin/python`, `dpkg -l python3-soapysdr`. If the system Python has it and the venv does not: symlink `SoapySDR.py` and `_SoapySDR*.so` from `/usr/lib/python3/dist-packages` into the venv's `site-packages` (no sudo). If it is not installed: `cd ~/overnight/soapy && apt-get download python3-soapysdr && dpkg -x *.deb .` and add the extracted `dist-packages` to `PYTHONPATH` (no sudo, nothing installed system-wide, package verified by apt); flag it, and write `sudo apt-get install -y python3-soapysdr` up as the proper user step. If neither works: W1's Pi check and W8's radio part are "not done". | 5 min |
| P1 | Pi | W0 step 4 (preflight, FPGA checksum), then the W1 Pi check. | 15 min |
| C1 | containers | **Pass 1.** Build `integration/phase-b-1` from `main` by merging, in this order, every reviewed branch of: W1, W2, W3, W4, W7. ruff and pytest on it. Then, one at a time: the five `tests/two_host/*.sh`, `BROKER_RESTART=1 tests/compose_smoke.sh`, `tests/compose_secure_smoke.sh`, `tests/compose_profiles_smoke.sh`, `tests/container_plugin_smoke.sh` (and `tests/compose_plugin_smoke.sh` if W7b exists). All green: merge the same branches into `main` in the same order with `--no-ff`, then check `git diff --quiet integration/phase-b-1 main`. | 35 min |
| C1b | local | Beside C1 (not a container): W2's dashboard smoke on a scratch database, and W0's commit and benchmark rows. | 15 min |
| W8 | both | Starts when pass 1 has merged (or at 09:50Z from `main` as it then is). 30 minute run. | 45 min |
| C2 | containers | **Pass 2**, started once W8's image build is done: `feature/pipelined-publishing` merged onto `main` in a worktree; the four suite groups named in W5. All green: merge. A timing failure while W8 runs is re-run once alone after W8 ends before it counts. Not green: merge only `feature/adr-0012-pipelined-publishing`. | 35 min |
| W9 | local | Housekeeping, after everything else has merged or been left. | 20 min |

If pass 1 fails: read which suite failed, drop the most likely branch (two-host identity or ACL: W3; delivery counts:
W2 or W3; plugin smoke: W7; anything rejecting events: W1), build `integration/phase-b-2`, and re-run the failed suite
plus `compose_secure_smoke.sh`. One retry. What is not validated stays unmerged and is reported with the failing output.

If the gate has not opened by 10:03Z: merge only what needs no suite (W6, the ADR-0012 branch, the W0 and W8 drafts
with their "not yet run" wording), run W9 on that, and report every other branch as "reviewed, not container-tested".

### What the morning report must contain
Per item: merged or not, and why; tests added; what was measured, with numbers; what is unverified. Separately, the
user steps that need sudo or a decision: `python3-soapysdr`; `qemu-user-static`; podman on the Pi (for ADR-0014);
FPGA 0.15.x; whether to commit the raw run data (it holds the radio's serial number); the router key.

---

## 4. ADR-0012, full text (paste at the end of `docs/ARCHITECTURE.md`)

```markdown
### ADR-0012: The edge publishes a window of events without waiting for each one
Proposed (2026-12-14). Becomes "Accepted" when the code merges, which needs every two-host test and the three stack
tests to pass. Until then ADR-0002 describes what runs.

**Problem.** The edge published one event, waited up to 5 s for the broker's acknowledgement (PUBACK), then published
the next, and it did this for up to 500 spooled events inside the same loop that polls the sensors. Measured in
`tests/two_host/flaky-link.sh` with a 600 ms round trip: about 1.6 events/s delivered of about 4/s produced, a backlog
that grew for as long as the link stayed slow, and no sensor polled while a long flush ran. Nothing was lost, but a
slow link turned into late data and missed polls.

**Decision.**
1. *Publishing never waits.* `publish` hands the event to the MQTT client and returns. While the node is not connected
   it raises at once, as before, so the spool remains the only buffer.
2. *A bounded window.* At most `SW_PUBLISH_WINDOW` events (default 16, at most 20, which is the broker's default
   limit for unacknowledged messages) may be waiting for a PUBACK. When the window is full the flush stops and tries
   again a moment later.
3. *A stall guard.* While the oldest unacknowledged publish is more than 2 s old, nothing new is sent. On a fast link
   this never triggers. On a slow or throttled one it turns the window into "send a batch, wait for it", so the node
   cannot pile data into a link that is not moving, and keepalive traffic is not stuck behind a queue.
4. *What counts as delivered does not change.* An event is finished only when **core** confirms it (ADR-0002). The
   PUBACK is used for two things only: to free a place in the window, and to start the 30 s timer after which an event
   core has not confirmed is published again. That timer starts at the PUBACK, as it did before, not at the send.
5. *Events in flight are not sent twice.* An event that has been handed over and has no PUBACK yet is skipped by the
   next flush. If no PUBACK comes for 90 s it is given up on: it becomes eligible again, a counter (`stalled`) goes up,
   and the window is halved (never below 1). Each PUBACK that arrives in time widens the window by one again.
6. *Flushing is decoupled from polling.* Sensors are polled on the tick as before. Between ticks the node flushes about
   every 100 ms. A flush costs two small spool queries and no network wait, so a tick takes the same time on a slow
   link as on a fast one.
7. *The acknowledgement mode is required with MQTT.* Without it a hand-over would count as delivery, which would be
   at-most-once. The node refuses to start that way. The in-memory transport used by tests and simulation is
   unchanged.

**What stays as it is.** At-least-once delivery with dedupe in core on (`node_id`, `event_id`); the spool, its eviction
limit and its erasure of delivered content; the 15 s keepalive and the roughly 22 s it takes to notice a dead link;
QoS 1; the broker configuration; core; the rate limit per node (core still defers what exceeds it, and the edge still
retries). Arrival order was never guaranteed, because retries already reorder events, and nothing in core depends on it.

**Consequences.**
- On a link with a 600 ms round trip the edge can deliver up to a window per round trip instead of one event.
  Measured: <fill in from the delay phase of tests/two_host/flaky-link.sh, events/s before and after; delete this
  sentence if it was not measured>.
- A dead link that has not been noticed yet now receives up to one window of events instead of one. They stay in the
  spool, the client sends them again when it reconnects, and if the outage lasted longer than 90 s the spool offers
  them as well, so each reconnect can produce up to one window of duplicates. Core answers them as duplicates.
- A node killed with events in flight sends them again at the next start; core dedupes.
- On a link slower than about one window in 90 s (roughly 90 bytes/s with the default window and typical events) the
  window shrinks to 1 and some events are sent twice. Still no loss.
- Memory is bounded: at most twice the window of messages is held by the MQTT client, each at most 64 KiB.
- New numbers in the node's `status()`: `in_flight`, `publish_window`, `stalled`.

**Alternatives considered.** Publishing from a second thread with the old blocking call: sensor polling would be free,
but throughput would still be one event per round trip and the spool would need to be shared between threads.
Batching several events into one MQTT message: fewer round trips, but it changes the wire format, core's ingest and
the per-event acknowledgement, and one bad event would affect its neighbours. QoS 2: no duplicates between edge and
broker, but it does not prove storage in core, which is what ADR-0002 is about, and it doubles the round trips.
An unbounded window: fastest on a good link, and it overruns a throttled one.

**Tests.** `tests/test_pipelined_delivery.py` (a flush never waits; nothing in flight is resent; stall and stale
rules; a simulated 600 ms link keeps up with four sensors and no tick exceeds 50 ms; loss, duplication and reordering
end with every event stored once). `tests/test_mqtt_transport.py`: the dead-link test now asserts no wait at all and
at most one window handed over, in place of "one publish, one wait". `tests/two_host/flaky-link.sh`: the delay phase
now requires 0.6 of the nominal rate, up from 0.2.

**Cost of reversing.** Low. `SW_PUBLISH_WINDOW=1` gives one event at a time again (still without blocking the polls);
the wire format, the spool and core are untouched, so the previous transport can be restored without a migration.
```

---

## 5. Defaults chosen where nobody could be asked
- Raw run directories under `research/overnight/` are not committed (serial number inside; not requested).
- The quality-flag list is closed and enforced (stricter than today).
- `node.status` is off unless the edge process turns it on, so simulations and fixtures do not change.
- Core flags a duplicate node id; it never refuses either edge's data.
- Rollups: the rain flag only, 15-minute UTC buckets, maintained by triggers.
- W5's code merges only on a full pass of the named suites; otherwise the ADR alone, as proposed.
- arm64 image build: not verified tonight (needs sudo for emulation); wheel availability is checked instead.
- Container per plugin: ADR only. CPU limit and manifest: tonight, if started by 07:45Z.
- W8 uses project `sw-int-srv` and ports 28301/28311, one 2 MSPS band at 915 MHz, and no camera device.
- If SoapySDR's Python binding is missing on the Pi, an unprivileged `apt-get download` plus `dpkg -x` into the home
  directory is allowed as a fallback and flagged; the proper fix is the user's `sudo apt-get install`.
