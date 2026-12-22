# Pi 5 endurance reconciliation

On 2026-12-21 UTC the test harness completed the [three-hour stage](../e209080-permanent/SUMMARY.md).
This is a receive-only, uncalibrated bench result on one xA9. The stage combined a synthetic edge
with a separate radio reader. The camera and GPS were outside this run.

- The controller measured 10,849 seconds from 02:07:47 to 05:08:36 UTC. Six radio reads ran as separate
  segments lasting 1,800 seconds each for the first five and 1,487 seconds for the last. Total receive
  time was 10,487 seconds, leaving 362 seconds of the controller interval outside measured acquisition.
  No continuity claim spans the segment boundaries.
- The segments delivered 104,869,920,768 samples at 10.000 MSPS. The largest interval between reads
  within a segment was 10.7 ms. All six recorded zero read errors, zero stalls over 50 ms and zero
  estimated missing samples. These counts do not validate gain, calibration or a known input.
- The edge process did not restart. The 482 controller snapshots tracked 891 distinct IDs. The final
  core count matched, with no observed missing IDs or missing acknowledgements in the core.
  Two scheduled 120-second broker outages started at 03:08:03 and 04:07:52. The backlogs of 7 and 6
  events drained in 6 and 16 seconds respectively.
- The controller reported failed SSH attempts at 03:40:16 through 03:41:41 and 04:20:15 through
  04:21:02. These are observation times. They do not measure exact outage durations. Pi uptime
  continued across both periods. The largest spacing between the Pi's own monitor samples was
  11 seconds. During this stage the 1,082 readings ranged from 45.0°C to 50.5°C with no throttle bits.
- The original 1 MSPS benchmark failed with 9,156 read intervals over 50 ms. Each 65,536-sample
  buffer takes 65.536 ms to fill at that rate. The original failure remains in the record. A separate
  retry uses 32,768 samples and the unchanged 50 ms threshold.

The [corrected run](corrected.json) passed over 600.02 seconds at 1.000 MSPS with 18,311 buffers
and 600,014,848 samples. The maximum observed read interval was 32.8 ms, with zero intervals
over 50 ms, zero read errors and zero estimated missing samples. The [interval log](corrected.progress)
contains 59 complete reporting intervals. This wall-clock benchmark cannot establish timestamp
continuity independently.

## Strict adapter checks

At 1, 5, 10 and 20 MSPS the short SoapySDR check passed, with no repetition or overflow
([strict-*.jsonl](series/), [controller log](series/first-controller.log), which ends in the 30 MSPS refusal).
At 30 MSPS both the read and the adapter poll flagged overflow. The qualification stopped.
[Three further cycles](repeat.log) reproduced the 30 MSPS failure every time, while 20 and
1 MSPS passed each time. The direct libbladeRF benchmark is a different read path. Its clean
30 MSPS result cannot establish that the SoapySDR path sustains that rate. Exclude 30 MSPS.
The monitored trials use only 1 MSPS with a fresh strict check before starting.

## Combined rehearsal and next gates

On 2026-12-21 from 05:21 to 05:31 UTC the [ten-minute sensor rehearsal](rehearsal.jsonl)
recorded 4,488 camera frames received, 20 gpsd reports and 40 SDR events. The camera reader
received about 7.48 frames per second. The detector was limited to 4 fps and emitted no
transitions. There were no staged crossings. No detection accuracy, GPS lock or timing
accuracy can be inferred. No frames, positions, identities or RF samples were saved.

Peak poll durations were 1.454 ms for GPS, 0.395 ms for SDR and 0.770 ms for camera. The
sensor worker reached 140,048 KiB peak RSS. Peak temperature was 50.7°C with zero throttle
flags and zero reported queue losses. The [parallel synthetic delivery check](rehearsal.delivery)
verified 235 distinct spool IDs, 170 of them already present at its first check. The final backlog and
missing counts were both zero.

The 24-hour stage started at 05:31:23 UTC. Only the GPS and receive-only SDR workers continue
alongside the separate synthetic TLS stream. The webcam was released. Completing the 24-hour
stage cleanly gates the 72-hour stage. Keep the workstation, Pi and network running and avoid
using the radio. The Pi checks local health every five seconds and stops on a missing workstation
heartbeat. See [live progress](PROGRESS.md) for actual completion and [software checks](CHECKS.md)
for the local suites. Physical power cycling and staged crossings require an operator.
