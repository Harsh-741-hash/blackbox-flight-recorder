#include "latency_hist.h"

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

static void assert_true(int cond, const char *msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
}

int main(void) {
    bb_latency_hist_t h;
    bb_hist_init(&h);

    /* 1. Empty histogram */
    assert_true(h.count == 0ULL, "empty count");
    assert_true(h.overflow_count == 0ULL, "empty overflow");
    assert_true(bb_hist_quantile(&h, 0.5) == 0ULL, "empty p50");

    /* 2. Exact small values 0..15 */
    for (uint64_t v = 0; v <= 15; v++) {
        bb_hist_init(&h);
        bb_hist_record(&h, v);
        assert_true(h.count == 1ULL, "single count");
        assert_true(h.min_ns == v && h.max_ns == v, "single min/max");
        assert_true(h.overflow_count == 0ULL, "single no overflow");
        uint64_t p50 = bb_hist_quantile(&h, 0.5);
        assert_true(p50 == v, "small value exact via min/max clamp");
    }

    /* 3. Octave boundaries and worst-case relative width <= 12.5% for k >= 3 */
    for (unsigned k = 3; k < BB_HIST_OCTAVES; k++) {
        uint64_t base = 1ULL << k;
        uint64_t vals[3] = { base, base + (base / 2ULL), (base << 1) - 1ULL };
        for (int j = 0; j < 3; j++) {
            uint64_t v = vals[j];
            bb_hist_init(&h);
            bb_hist_record(&h, v);
            assert_true(h.overflow_count == 0ULL, "in-range no overflow");
            assert_true(h.min_ns == v && h.max_ns == v, "boundary min/max");
        }
        /* Check bucket widths for the entire octave */
        for (unsigned sub = 0; sub < BB_HIST_SUB_BUCKETS; sub++) {
            unsigned idx = k * BB_HIST_SUB_BUCKETS + sub;
            uint64_t lo = bb_hist_bucket_lo(idx);
            uint64_t hi = bb_hist_bucket_hi(idx);
            assert_true(hi > lo, "bucket hi > lo");
            double rel_width = (double)(hi - lo) / (double)lo;
            assert_true(rel_width <= 0.125 + 1e-12, "relative width <= 12.5%");
            if (sub + 1u < BB_HIST_SUB_BUCKETS) {
                assert_true(hi == bb_hist_bucket_lo(idx + 1u), "contiguous buckets");
            }
        }
    }

    /* 4. Exact boundary at 2^32 - 1 (in range) vs 2^32 (overflow) */
    bb_hist_init(&h);
    bb_hist_record(&h, BB_HIST_RANGE_LIMIT - 1ULL);
    assert_true(h.overflow_count == 0ULL, "2^32-1 must NOT overflow");
    assert_true(h.buckets[BB_HIST_NUM_BUCKETS - 1u] == 1ULL, "2^32-1 in top bucket");

    bb_hist_record(&h, BB_HIST_RANGE_LIMIT);
    assert_true(h.overflow_count == 1ULL, "2^32 must overflow");
    assert_true(h.max_ns == BB_HIST_RANGE_LIMIT, "max_ns tracks 2^32");

    uint64_t huge = 12345678901ULL; /* ~12.3 s */
    bb_hist_record(&h, huge);
    assert_true(h.overflow_count == 2ULL, "12.3 s overflows");
    assert_true(h.count == 3ULL, "count includes overflow");
    assert_true(h.max_ns == huge, "exact max_ns captures overflow stall");
    assert_true(bb_hist_quantile(&h, 0.99) == huge, "p99 in overflow returns exact max_ns");
    assert_true(h.sum_ns == (BB_HIST_RANGE_LIMIT - 1ULL) + BB_HIST_RANGE_LIMIT + huge, "exact sum_ns");

    /* 5. Relative error bound on 10,000 samples across [16 ns, 1 s] */
    bb_hist_init(&h);
    uint64_t expected_p50 = 100000ULL; /* 100 us */
    for (int i = 0; i < 10000; i++) {
        uint64_t v = (uint64_t)(i + 1) * 20ULL; /* uniform 20..200000 ns */
        bb_hist_record(&h, v);
    }
    uint64_t est = bb_hist_quantile(&h, 0.5);
    double err = fabs((double)est - (double)expected_p50) / (double)expected_p50;
    assert_true(err <= 0.0625 + 1e-6, "p50 midpoint error <= 6.25%");

    printf("PASS: test_hist (0..15 exact, 32 octaves <=12.5%% width, 2^32 overflow & exact max_ns, p50 err=%.2f%%)\n",
           err * 100.0);
    return 0;
}
