# Permanent Pi radio setup, 2026-12-21 UTC

The Pi account on pico now uses FPGA 0.16.0, libbladeRF 2.6.0 and SoapyBladeRF 0.4.2
rebuilt against 2.6.0 headers. FX3 remains at 2.6.0. The host loads the FPGA from
`~/.config/Nuand/bladeRF/hostedxA9.rbf`. Neither FX3 nor FPGA flash was written.
The installed host file SHA-256 is 3004467110e2b2790c8f6128f998c2149905a88eed91a87f11af3db524d60c65.

## Scope and rollback

- The versioned installation lives at `~/.local/opt/signalweave-radio-2025.10`. Its backup
  directory holds the original FPGA image and receiver benchmark with checksums.
- The SignalWeave environment `~/sw-venv` selects the private SoapySDR root through
  `lib/python3.13/site-packages/signalweave_radio.pth`. Recreating that environment requires
  restoring the saved .pth file from the installation. The rebuilt plugin and benchmark resolve
  the private library using a linker search path. System packages were left untouched.
- A new login shell uses wrappers in `~/.local/bin`. In a non-login SSH command use
  `~/.local/bin/bladeRF-cli -e version` and `~/sw-venv/bin/sw-radio-check` explicitly.
  Avoid the distribution's old plugin and library with this image. Never mix headers and library
  versions. See [the comparison measurements](../e209080-radio/README.md).
- If rollback is needed, first stop any radio users and the test run. On the Pi as the installing
  user, run `~/.local/opt/signalweave-radio-2025.10/rollback.sh`. This restores the original host
  image and benchmark, removes the installation's links and Python configuration, and reloads the
  previous FPGA. That previous combination has the known padding issue. The rollback script was
  syntax checked. It has not been run against the permanent installation.

## Verification

A fresh login found the new CLI, library, FPGA and plugin. The adapter kept all samples without
repetition or overflow at 1, 2 and 5 MSPS. Both 2 MSPS event types carried only the uncalibrated
flag. Six four-second timestamp checks from 1 through 30 MSPS covered 8,304 reads and 272,105,472
samples with zero gaps, short reads, overruns or errors. See [verification counts](verify.log).
A physical power cycle and calibrated signal test are outstanding. SDR remains experimental.

The full runner started at 00:17:57 UTC in workstation tmux session sw-endurance-e209080.
It uses an isolated project, spool, secrets and a server image built from e209080. Temporary
runner edits select those paths and the new user tools, scope cleanup to this run and correct
the recorded FPGA version. Timings and pass criteria are unchanged. See [live log](run.log)
and [stage results](results.json). The unmodified 65,536-sample buffer takes 65.536 ms at
1 MSPS, so the 50 ms stall rule is expected to fail there even at nominal throughput.
