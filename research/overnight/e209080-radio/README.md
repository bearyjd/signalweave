# bladeRF xA9 buffer diagnosis

Pi 5, USB SuperSpeed, FX3 firmware 2.6.0, 915 MHz receive only. The host image's SHA-256 matched
[Nuand's 0.14.0 xA9 image](https://www.nuand.com/fpga/v0.14.0/hostedxA9.rbf.sha256sum).
The trial used [Nuand's verified 0.16.0 xA9 image](https://www.nuand.com/fpga/v0.16.0/hostedxA9.rbf.sha256sum)
in volatile FPGA memory. No flash writes, OS package installations, raw samples or payloads.

## Diagnosis

Nuand's [bladeRF 2 compatibility table](https://github.com/Nuand/bladeRF/blob/2025.10/host/libraries/libbladeRF/src/board/bladerf2/compatibility.c#L15-L18)
requires FPGA 0.16.0 or later for firmware 2.6.0. The [SuperSpeed buffer constants](https://github.com/Nuand/bladeRF/blob/2025.10/host/libraries/libbladeRF/src/backend/usb/usb.h#L63-L82)
changed from 2,048 bytes to 8,192 bytes. The 4:1 size ratio fits the observed held blocks.
libbladeRF 2.6.0 refused to initialize the original pair with an FPGA update required error.
The 2.5.0 library warned about unknown firmware but allowed streaming.

Plain 16-bit complex reads with the same 2.5.0 host library and 1 MSPS requested delivered
3.998 MSPS with FPGA 0.14.0 and 1.000 MSPS with FPGA 0.16.0. That isolates the padding change
to the FPGA configuration on this device. The original SoapyBladeRF plugin reported overflow in both
cases at 1, 2 and 5 MSPS. With FPGA 0.16.0 the repeat factor fell from four to one at all three rates.

## Driver controls

A library-only swap produced misleading results. In the
[older header](https://github.com/Nuand/bladeRF/blob/2024.05/host/libraries/libbladeRF/include/libbladeRF.h)
the metadata format follows plain SC16. In the
[new header](https://github.com/Nuand/bladeRF/blob/2025.10/host/libraries/libbladeRF/include/libbladeRF.h#L2141-L2198)
a packed format occupies that position. The mixed-build probe had no meaningful timestamp progression.
Discarded its metadata and overflow results. Plain SC16 remains format zero.

For the matched trial, both the timestamp probe and [SoapyBladeRF 0.4.2](https://github.com/pothosware/SoapyBladeRF/blob/soapy-bladerf-0.4.2/bladeRF_Streaming.cpp#L102-L111)
were compiled with the matching Debian 0.2025.10-2 headers and run against the unpacked libbladeRF
2.6.0 library. SoapySDR 0.8.1 loaded the rebuilt plugin from a private module directory.

## Limits

The plain-format 65,536-sample read takes 65.536 ms at 1 MSPS by design. The original 50 ms
stall gate counted 77 long reads with either host library on FPGA 0.16.0. That check still fails.
Use smaller buffers in a separate diagnostic before drawing conclusions from that count.
The metadata probe uses 32,768 samples per read, counts discontinuities against the previous start
plus the actual sample count, and checks the radio's overrun status. This cannot validate gain,
frequency accuracy or the content of samples without a known signal. SDR remains experimental.

## Matched configuration, 2026-12-20 to 2026-12-21 UTC

[Aggregate measurements](measurements.json). Each of three passes opened six separate four-second
metadata streams at 1, 2, 5, 10, 20 and 30 MSPS. Across 24,912 reads (816,316,416 samples), the probe
counted zero timestamp discontinuities, overruns, short reads or read errors. The separate SoapySDR
diagnostic read 262,144 samples per rate at 1, 2 and 5 MSPS on each pass. All nine checks had
factor one and no overflow. All three 2 MSPS adapter polls returned both expected events with only
the uncalibrated flag. No throttling was observed.

The original libbladeRF 2.5.0 and FPGA 0.14.0 were verified again after the tests. The original
host image hash was unchanged. The issue will recur with that configuration. For deployment,
keep FX3 2.6.0, use the 0.16.0 xA9 host image and libbladeRF 2.6.0 together with a plugin built
against the matching headers. Retest after a cold start and under sustained load before promoting
any hardware claim.
