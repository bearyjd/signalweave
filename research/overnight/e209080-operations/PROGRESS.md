# Automated trial progress

**Added 2026-12-22: the day stage did not pass.** The workstation shut down at 20:35 UTC on 2026-12-21 and the Pi's
last day-stage record is 20:37:53 UTC (about 15.1 h). The three-day stage never started. What follows is the last
automated checkpoint.

2026-12-21 20:34:39 UTC

Series running. See [software checks](CHECKS.md) and [endurance details](../e209080-permanent/STATUS.md).

| Stage | Result |
|---|---|
| Three-hour soak | PASS |
| Soak delivery | 891 observed, 0 missing |
| Corrected 1 MSPS | Passed |
| 30 MSPS Soapy | Failed overflow gate. Excluded from the 1 MSPS trials. |
| Clean Soapy checks (MSPS) | 1, 5, 10, 20 |
| rehearsal | Passed. Last checkpoint 2026-12-21 05:31:22 UTC, 0.173 h elapsed, 235 distinct verified, 0 pending, 0 missing |
| day | In progress. Last checkpoint 2026-12-21 20:34:32 UTC, 15.053 h elapsed, 6654 distinct verified, 0 pending, 0 missing |
| three-days | Queued |

The separate synthetic delivery check includes existing trial spool history. A pass requires both the sensor and delivery checks to finish. Hours reported here reflect elapsed checkpoints. They are not a hardware qualification.
