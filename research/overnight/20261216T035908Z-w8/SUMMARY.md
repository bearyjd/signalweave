# Pi quick start run 20261216T035908Z

30 minutes, radio: SIMULATED; real camera /dev/video0 beside the simulated one, commit 479d349

| Check | Result | Detail |
|---|---|---|
| 1. the node reports: /api/nodes has node-pi, fresh, remote_settings true | pass | reported 2026-12-16T04:29:28.212181Z, stale False, remote_settings True |
| 2. rf.band_power for ism_915 comes from the real radio (synthetic false, adapter spectrum), at least 25 per 30 minutes, with their flags | not done | run with --sdr sim: no radio was read |
| 3. events of the simulated adapters carry synthetic true | pass | 184 events from simulated adapters, 0 not marked synthetic; real camera: 21 events, 0 marked synthetic, 0 degraded or failed reports |
| 4. settings pushes: node-pi-wx off and on from the API; both applied, the sensor shows disabled then ok | pass | disabled: command applied, sensor disabled; ok: command applied, sensor ok |
| 5. tests/dashboard_smoke.py passes against the running API | pass | 51 passed, 0 failed (arrivals and zones may be the simulated camera's) |
| 6. no loss: every spool row marked sent is in core, backlog 0 at the end | pass | 214 rows in the spool, 214 marked sent, 0 of those not in core, 0 rows not in core at all, backlog 0 |

Edge RSS max 132.7 MiB; CPU since start 108.27 % of one core.
get_throttled before throttled=0x0, after throttled=0x0.

