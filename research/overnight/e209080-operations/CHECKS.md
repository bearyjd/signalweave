# Pi operations checks

Trial base `e209080`, local branch `feat/pi-operations` through `70bc390`. These measurements are experimental.

## Replayed synthetic snapshot

One 35-day seeded SQLite fixture with 254,432 events, restored separately for each revision. Fixed the attention reference at the latest event. Median process CPU milliseconds over three requests after a warm-up. The 90-day query covers the available 35 days. Delete figures are median process CPU seconds for four successive disjoint seven-day ranges. Shared workstation, no wall-time guarantee.

| Revision | DB bytes after open | Summary 1d | Summary 90d | Progress 1d | Progress 90d | Delete 7d |
|---|---:|---:|---:|---:|---:|---:|
| e209080 | 310329344 | 172 | 576 | 85 | 504 | 2.031 |
| 70bc390 | 311418880 | 157 | 392 | 73 | 259 | 2.189 |

Response byte digests agreed in all four comparisons. The same four removals deleted 50,886, 50,889, 50,888 and 50,889 rows. Original survivor IDs agreed. Both rollup and audit verifiers passed. Deletion speedup was not established.

Separate paired ingest check in memory. Replay the first 4,100 events by timestamp, then 4,100 camera health events, into two instances with and without the partial index. Alternate the order for every 50-row batch and exclude the first 100 events. The median ratio of indexed to unindexed batch CPU time was 1.0003 on mixed events and 1.0341 on camera health events. The on-disk results on a busy host varied substantially.

## Automated checks

- Read browser check, 249 passed, 0 failed.
- Write browser check, 262 passed, 0 failed.
- Masked write browser check, aborted with an out-of-window fixture, rerun using current generated dates.
- Masked write browser check, interrupted by a SQLite disk I/O error during sign-out, retried on private storage.
- Masked write browser check, 264 passed, 0 failed.
Only the SQLite retry has its log here ([sqlite-retry.log](series/sqlite-retry.log)); the other lines were copied from
the workstation's output, whose logs were not kept.

- sqlite suite, 39 failed, 2017 passed, 11 skipped, 1 warning, 5 errors in 519.89s (0:08:39).
- pg suite, 1992 passed, 80 skipped, 1 warning in 1378.84s (0:22:58).
- SQLite private-storage retry, 2061 passed, 11 skipped, 1 warning in 677.58s (0:11:17).
- The first SQLite run recorded 36 disk-quota errors and eight SQLite I/O errors on shared temporary storage.
- compose_smoke exited 0.
- compose_secure_smoke exited 0.
- compose_profiles_smoke exited 0.
- two_host_run exited 0.
- Two-host suite reported 5 skipped checks. Both projects share one workstation.

Read and write runs used the standard simulator. Dedicated masked run sets the simulator’s neighbor_masked zone. Browser walk checks use synthetic data. They do not measure real detection accuracy.
