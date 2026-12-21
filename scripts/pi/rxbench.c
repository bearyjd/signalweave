/*
 * rxbench: receive-only bladeRF throughput and sample-loss counter (test B2).
 *
 * RECEIVE ONLY. Only the RX channel is configured and enabled; this file has no transmit path (no TX channel,
 * no TX stream configuration, nothing written to the radio). The samples are read into a buffer, counted and
 * discarded: they are never stored, decoded or analysed.
 *
 * How loss is detected: the radio's sample clock runs at the requested rate from the moment RX is enabled, and
 * every read blocks until that many samples exist. If this process (or the USB path) falls behind for long
 * enough, the radio's FIFO overflows and samples are dropped, so the total delivered falls short of
 * rate x elapsed time. "samples_missing" is that shortfall minus a small allowance for samples still in flight
 * (4 buffers). Also reported: read timeouts/errors, the longest gap between buffers, and how many gaps exceeded
 * 50 ms. KNOWN ANOMALY on the first bring-up (2026-12-14): the radio delivered exactly 4.00x the requested rate at
 * every rate up to the USB limit (about 92 MSPS), so "clock_factor" is reported and the shortfall is only meaningful
 * when it is 1.0. Judge loss from stalls, read errors and interval-rate stability, not from samples_missing alone.
 * The libbladeRF timestamp-metadata format was tried and is not used: on this host (libbladeRF 2.5.0,
 * firmware 2.6.0) timestamped reads fail with BLADERF_ERR_TIME_PAST and unconstrained reads return partial
 * buffers that are always flagged, so it cannot separate real overruns from partial reads. (Seen during bring-up;
 * no log of those reads was kept.)
 *
 * Build:  gcc -O2 -Wall -o rxbench rxbench.c -lbladeRF
 * Run:    rxbench --rate 10000000 --seconds 600 [--freq 915000000] [--gain 30] [--log progress.jsonl]
 * Result: one JSON object on stdout. Exit 0 = ran to the end (loss is a result, not an error);
 *         exit 2 = could not run (no device, rate refused), with {"error": "..."} on stdout.
 */
#include <libbladeRF.h>
#include <inttypes.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>

static volatile sig_atomic_t stop_flag;
static void on_signal(int s) { (void)s; stop_flag = 1; }

static double now_s(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}

static double cpu_s(void)
{
    struct rusage r;
    getrusage(RUSAGE_SELF, &r);
    return r.ru_utime.tv_sec + r.ru_utime.tv_usec * 1e-6 + r.ru_stime.tv_sec + r.ru_stime.tv_usec * 1e-6;
}

static int fail(const char *what, int status)
{
    printf("{\"error\": \"%s: %s\"}\n", what, bladerf_strerror(status));
    return 2;
}

int main(int argc, char **argv)
{
    double rate = 1e6, seconds = 10, freq = 915e6;
    int gain = 30;
    const char *logpath = NULL;
    for (int i = 1; i + 1 < argc; i += 2) {
        if (!strcmp(argv[i], "--rate")) rate = atof(argv[i + 1]);
        else if (!strcmp(argv[i], "--seconds")) seconds = atof(argv[i + 1]);
        else if (!strcmp(argv[i], "--freq")) freq = atof(argv[i + 1]);
        else if (!strcmp(argv[i], "--gain")) gain = atoi(argv[i + 1]);
        else if (!strcmp(argv[i], "--log")) logpath = argv[i + 1];
        else { printf("{\"error\": \"unknown argument %s\"}\n", argv[i]); return 2; }
    }
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    bladerf_log_set_verbosity(BLADERF_LOG_LEVEL_WARNING);

    struct bladerf *dev = NULL;
    int st = bladerf_open(&dev, NULL);
    if (st) return fail("open", st);

    const bladerf_channel ch = BLADERF_CHANNEL_RX(0);
    bladerf_sample_rate actual_rate = 0;
    bladerf_bandwidth actual_bw = 0;
    st = bladerf_set_sample_rate(dev, ch, (bladerf_sample_rate)rate, &actual_rate);
    if (st) { bladerf_close(dev); return fail("set_sample_rate", st); }
    unsigned bw = (unsigned)(actual_rate * 0.8);
    if (bw < 200000) bw = 200000;
    st = bladerf_set_bandwidth(dev, ch, bw, &actual_bw);
    if (!st) st = bladerf_set_frequency(dev, ch, (bladerf_frequency)freq);
    if (!st) st = bladerf_set_gain_mode(dev, ch, BLADERF_GAIN_MGC);
    if (!st) st = bladerf_set_gain(dev, ch, gain);
    if (st) { bladerf_close(dev); return fail("tune", st); }

    /* At 1 MSPS, 65536 samples take 65.536 ms. Keep the 50 ms stall test
     * and use a smaller transfer so even a healthy read finishes in time. */
    const unsigned buf_samples = actual_rate < 2000000 ? 32768 : 65536;
    st = bladerf_sync_config(dev, BLADERF_RX_X1, BLADERF_FORMAT_SC16_Q11, 64, buf_samples, 32, 3500);
    if (st) { bladerf_close(dev); return fail("sync_config", st); }
    double t_enable = now_s(), c0 = cpu_s();
    st = bladerf_enable_module(dev, ch, true);
    if (st) { bladerf_close(dev); return fail("enable_rx", st); }

    int16_t *buf = malloc((size_t)buf_samples * 2 * sizeof(int16_t));
    FILE *lf = logpath ? fopen(logpath, "w") : NULL;
    uint64_t buffers = 0, samples = 0, errors = 0, slow = 0;
    double max_gap = 0, last = now_s(), last_log = last;
    uint64_t log_samples = 0;
    const double end = t_enable + seconds;

    while (!stop_flag && now_s() < end) {
        st = bladerf_sync_rx(dev, buf, buf_samples, NULL, 3500);
        double t = now_s();
        if (st) {                       /* timeout or stream error: count it, give up after many */
            if (++errors > 50) break;
            last = t;
            continue;
        }
        buffers++;
        samples += buf_samples;
        if (t - last > max_gap) max_gap = t - last;
        if (t - last > 0.05) slow++;
        last = t;
        if (lf && t - last_log >= 10) {
            double msps = (double)(samples - log_samples) / (t - last_log) / 1e6;   /* delivered in this interval */
            fprintf(lf, "{\"t\": %.1f, \"buffer_samples\": %u, \"buffers\": %" PRIu64 ", \"samples\": %" PRIu64 ", \"interval_msps\": %.3f, "
                    "\"max_gap_s\": %.4f, \"gaps_over_50ms\": %" PRIu64 ", \"errors\": %" PRIu64 "}\n",
                    t - t_enable, buf_samples, buffers, samples, msps, max_gap, slow, errors);
            log_samples = samples;
            fflush(lf);
            last_log = t;
        }
    }
    double wall = now_s() - t_enable, cpu = cpu_s() - c0;
    bladerf_enable_module(dev, ch, false);
    bladerf_close(dev);
    if (lf) fclose(lf);
    free(buf);
    double expected = wall * actual_rate;
    double missing = expected - (double)samples - 4.0 * buf_samples;
    if (missing < 0) missing = 0;

    printf("{\"requested_rate\": %.0f, \"actual_rate\": %" PRIu32 ", \"bandwidth\": %" PRIu32 ", \"frequency\": %.0f, "
           "\"gain_db\": %d, \"format\": \"SC16_Q11\", \"wall_s\": %.2f, \"cpu_s\": %.2f, "
           "\"cpu_percent_of_one_core\": %.1f, \"buffer_samples\": %u, \"buffers\": %" PRIu64 ", \"samples\": %" PRIu64 ", "
           "\"expected_samples\": %.0f, \"delivered_msps\": %.3f, \"clock_factor\": %.4f, "
           "\"samples_missing\": %.0f, \"missing_percent\": %.4f, "
           "\"max_gap_s\": %.4f, \"gaps_over_50ms\": %" PRIu64 ", \"read_errors\": %" PRIu64 ", "
           "\"stopped_early\": %s}\n",
           rate, actual_rate, actual_bw, freq, gain, wall, cpu, wall > 0 ? 100.0 * cpu / wall : 0.0, buf_samples, buffers, samples,
           expected, wall > 0 ? samples / wall / 1e6 : 0.0, expected > 0 ? samples / expected : 0.0,
           missing, expected > 0 ? 100.0 * missing / expected : 0.0, max_gap, slow, errors,
           stop_flag || errors > 50 ? "true" : "false");
    return 0;
}
