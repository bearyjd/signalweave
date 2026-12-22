# Pi endurance run

**Finished**

2026-12-21T05:08:36Z done: /home/user/workspace/bearyjd/signalweave/research/overnight/e209080-permanent/SUMMARY.md

| Stage | Result |
|---|---|
| preflight checks | PASS |
| B1 bladeRF identify | PASS |
| B9 power and thermal | PASS |
| B2 receive-only sweep | FAIL |
| B3 spectrum aggregation cost | PASS |
| B8/B10 broker outages and edge kill | PASS |
| soak: edge + bladeRF receive | PASS |

- 1 MSPS **FAIL**. Delivered 1.0 MSPS. 9156 gaps over 50 ms (longest 0.0658 s)

- 5 MSPS **PASS**. Delivered 5.0 MSPS. 

- 10 MSPS **PASS**. Delivered 10.0 MSPS. 

- 20 MSPS **PASS**. Delivered 20.0 MSPS. 

- 30 MSPS **PASS**. Delivered 30.0 MSPS. This is the direct libbladeRF read path only; through SoapySDR, which the
  adapter uses, 30 MSPS fails on overflow ([operations](../e209080-operations/ENDURANCE.md)).

At 1 MSPS the 65,536-sample read spans 65.536 ms. The 50 ms gate remains unchanged. Its result alone cannot establish sample loss.

b8_b10 tracked 90 distinct events. 0 were missing in core.

soak tracked 891 distinct events. 0 were missing in core.

Final device check recorded.

[Installation and scope](INSTALL.md) · [Run log](run.log) · [Details](results.json)
