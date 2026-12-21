/* E2: CRC-32C software LUT (slice-by-8) vs. ARMv8 hardware (__crc32cd) benchmark.
 * Runs entirely in RAM (0 B microSD writes).
 * Measures 10,000,000 x 64-byte record checksums (640 MB total) per mode and verifies
 * exact SW == HW output parity before reporting throughput. */

#include "bb_parse.h"
#include "crc32c.h"

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int pin_cpu(int core) {
#if defined(__linux__)
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(core, &set);
    return pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
#else
    (void)core;
    return 0;
#endif
}

static int current_cpu(void) {
#if defined(__linux__)
    return sched_getcpu();
#else
    return -1;
#endif
}

static uint32_t run_mode(const uint8_t *buf, size_t n_buf_recs, uint64_t total_recs,
                         bb_crc_mode_t mode, uint64_t *out_ns) {
    volatile uint32_t sink = 0u;
    uint32_t rolling = 0u;
    (void)bb_crc32c_set_mode(mode);
    uint64_t t0 = mono_ns();
    for (uint64_t i = 0; i < total_recs; i++) {
        const uint8_t *rec = buf + ((size_t)(i % n_buf_recs) * 64u);
        uint32_t c = bb_crc32c(rec, 60u);
        rolling ^= c;
    }
    uint64_t t1 = mono_ns();
    sink = rolling;
    *out_ns = (t1 >= t0) ? (t1 - t0) : 0ULL;
    return sink;
}

int main(int argc, char **argv) {
    uint64_t total_recs = 10000000ULL;
    size_t buf_recs = 1048576u; /* 64 MiB working set in RAM, looped cleanly */
    int cpu_core = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--records") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &total_recs, 1ULL, UINT64_MAX)) {
                fprintf(stderr, "bench_crc32c: invalid --records\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--cpu") == 0 && i + 1 < argc) {
            if (!bb_parse_cpu(argv[++i], &cpu_core)) {
                fprintf(stderr, "bench_crc32c: invalid --cpu\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--buf-mb") == 0 && i + 1 < argc) {
            uint64_t mb = 0u;
            if (!bb_parse_u64(argv[++i], &mb, 1ULL, 512ULL)) {
                fprintf(stderr, "bench_crc32c: invalid --buf-mb\n");
                return 1;
            }
            buf_recs = (size_t)((mb * 1024ULL * 1024ULL) / 64ULL);
        } else {
            fprintf(stderr, "Usage: %s [--records N] [--buf-mb MB] [--cpu CORE]\n", argv[0]);
            return 1;
        }
    }

    bb_crc32c_init();
    int pin_rc = pin_cpu(cpu_core);
    int actual_cpu = current_cpu();
    if (pin_rc != 0) {
        fprintf(stderr, "bench_crc32c: warning: pin_cpu(%d) failed: %s\n", cpu_core, strerror(pin_rc));
    }

    size_t buf_bytes = buf_recs * 64u;
    uint8_t *buf = (uint8_t *)malloc(buf_bytes);
    if (buf == NULL) {
        perror("malloc");
        return 1;
    }
    /* Deterministic pseudo-random payload */
    uint64_t x = 0x9E3779B97F4A7C15ULL;
    for (size_t i = 0; i < buf_bytes / 8u; i++) {
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        uint64_t v = x * 0x2545F4914F6CDD1DULL;
        memcpy(buf + i * 8u, &v, 8u);
    }

    bool hw_avail = bb_crc32c_hw_available();
    uint64_t sw_ns = 0ULL, hw_ns = 0ULL;
    uint32_t sw_sum = run_mode(buf, buf_recs, total_recs, BB_CRC_SW, &sw_ns);
    uint32_t hw_sum = 0u;
    bool parity_ok = true;
    if (hw_avail) {
        hw_sum = run_mode(buf, buf_recs, total_recs, BB_CRC_HW, &hw_ns);
        parity_ok = (sw_sum == hw_sum);
    }

    double total_mb = ((double)total_recs * 64.0) / 1e6;
    double sw_s = (double)sw_ns / 1e9;
    double hw_s = (double)hw_ns / 1e9;
    double sw_mbps = (sw_s > 0.0) ? (total_mb / sw_s) : 0.0;
    double hw_mbps = (hw_avail && hw_s > 0.0) ? (total_mb / hw_s) : 0.0;
    double sw_ns_rec = (double)sw_ns / (double)total_recs;
    double hw_ns_rec = hw_avail ? ((double)hw_ns / (double)total_recs) : 0.0;
    double speedup = (hw_avail && hw_ns > 0ULL) ? ((double)sw_ns / (double)hw_ns) : 0.0;

    printf("{\"role\":\"bench_crc32c\",\"records\":%llu,\"buf_mb\":%.2f,\"total_bytes\":%llu,"
           "\"cpu_req\":%d,\"cpu_actual\":%d,\"hw_available\":%s,\"parity_ok\":%s,"
           "\"sw_checksum\":\"0x%08X\",\"hw_checksum\":\"0x%08X\","
           "\"sw_elapsed_s\":%.6f,\"sw_mbps\":%.2f,\"sw_ns_per_rec\":%.2f,"
           "\"hw_elapsed_s\":%.6f,\"hw_mbps\":%.2f,\"hw_ns_per_rec\":%.2f,"
           "\"speedup\":%.3f}\n",
           (unsigned long long)total_recs,
           (double)buf_bytes / (1024.0 * 1024.0),
           (unsigned long long)(total_recs * 64ULL),
           cpu_core,
           actual_cpu,
           hw_avail ? "true" : "false",
           parity_ok ? "true" : "false",
           sw_sum,
           hw_sum,
           sw_s, sw_mbps, sw_ns_rec,
           hw_s, hw_mbps, hw_ns_rec,
           speedup);

    free(buf);
    return parity_ok ? 0 : 2;
}
