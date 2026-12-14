# Pi quick start run 20261214T090948Z

30 minutes, radio: bladeRF via SoapySDR, commit 3bef0c6

| Check | Result | Detail |
|---|---|---|
| 1. the node reports: /api/nodes has node-pi, fresh, remote_settings true | pass | reported 2026-12-14T09:40:06.903281Z, stale False, remote_settings True |
| 2. rf.band_power for ism_915 comes from the real radio (synthetic false, adapter spectrum), at least 25 per 30 minutes, with their flags | pass | 30 events (need 25), 0 not from the real radio, 0 without the uncalibrated flag |
| 3. events of the simulated adapters carry synthetic true | pass | 801 events from simulated adapters, 0 not marked synthetic |
| 4. settings pushes: node-pi-wx off and on from the API; both applied, the sensor shows disabled then ok | pass | disabled: command applied, sensor disabled; ok: command applied, sensor ok |
| 5. tests/dashboard_smoke.py passes against the running API | pass | 43 passed, 0 failed |
| 6. no loss: every spool row marked sent is in core, backlog 0 at the end | pass | 880 rows in the spool, 880 marked sent, 0 of those not in core, 0 rows not in core at all, backlog 0 |

Edge RSS max 56.9 MiB; CPU since start 3.18 % of one core.
get_throttled before throttled=0x0, after throttled=0x0.

