# Automated trial progress

**Added 2026-12-22: the day stage did not pass.** The workstation shut down at 20:35:42 UTC on 2026-12-21 (the end of
its previous boot in `journalctl --list-boots`; not otherwise recorded here). Raw files in [series](series/):
- the Pi's sensor log [day.jsonl](series/day.jsonl): 10,869 samples from 05:31:28 to 20:37:53 UTC, 15.11 h, no sample
  spacing over 5.2 s, peak 50.7 °C, no throttle bits, 0 queue losses, 1,811 GPS and 3,622 SDR reports, all receive-only;
- the delivery check [day.delivery](series/day.delivery): 2,087 checkpoints to 54,242 s (15.07 h), last 6,659 distinct
  verified, never a missing id (pending reached 5 at one checkpoint and was 0 at the next).
The three-day stage never started. The page below was written by the controller at its last update; its "in progress"
rows are superseded by this note.

2026-12-21 20:34:39 UTC

Series stopped (see above). See [software checks](CHECKS.md) and [endurance details](../e209080-permanent/STATUS.md).

| Stage | Result |
|---|---|
| Three-hour soak | PASS |
| Soak delivery | 891 observed, 0 missing |
| Corrected 1 MSPS | Passed |
| 30 MSPS Soapy | Failed overflow gate. Excluded from the 1 MSPS trials. |
| Clean Soapy checks (MSPS) | 1, 5, 10, 20 ([strict-*.jsonl](series/)) |
| rehearsal | Passed. Last checkpoint 2026-12-21 05:31:22 UTC, 0.173 h elapsed, 235 distinct verified, 0 pending, 0 missing |
| day | **Not a pass**: stopped at about 15.1 h when the workstation shut down. Last delivery checkpoint 15.07 h, 6659 distinct verified, 0 missing |
| three-days | Not started |

The separate synthetic delivery check includes existing trial spool history. A pass requires both the sensor and delivery checks to finish. Hours reported here reflect elapsed checkpoints. They are not a hardware qualification.
