#ifndef BB_LATENCY_HIST_H
#define BB_LATENCY_HIST_H

#include <stdint.h>
#include <string.h>

/* Fixed-memory log-linear histogram: 32 octaves x 8 linear sub-buckets/octave = 256 counters (2 KiB).
 * Covers [0, 2^32) ns (~4.29 s). Worst-case relative bin width is 1/8 = 12.5% (+-6.25% midpoint).
 * Samples >= 2^32 ns increment overflow_count and are still captured exactly by max_ns. */

#define BB_HIST_OCTAVES     32u
#define BB_HIST_SUB_BUCKETS 8u
#define BB_HIST_NUM_BUCKETS (BB_HIST_OCTAVES * BB_HIST_SUB_BUCKETS)
#define BB_HIST_RANGE_LIMIT (1ULL << BB_HIST_OCTAVES) /* 4,294,967,296 ns */

typedef struct {
    uint64_t buckets[BB_HIST_NUM_BUCKETS];
    uint64_t overflow_count;
    uint64_t count;
    uint64_t sum_ns;
    uint64_t min_ns;
    uint64_t max_ns;
} bb_latency_hist_t;

_Static_assert(sizeof(((bb_latency_hist_t *)0)->buckets) == 2048, "histogram buckets must be 2 KiB");

static inline void bb_hist_init(bb_latency_hist_t *h) {
    memset(h, 0, sizeof(*h));
    h->min_ns = UINT64_MAX;
}

static inline void bb_hist_record(bb_latency_hist_t *h, uint64_t ns) {
    h->count++;
    h->sum_ns += ns;
    if (ns < h->min_ns) {
        h->min_ns = ns;
    }
    if (ns > h->max_ns) {
        h->max_ns = ns;
    }

    if (ns >= BB_HIST_RANGE_LIMIT) {
        h->overflow_count++;
        return;
    }

    if (ns == 0ULL) {
        h->buckets[0]++;
        return;
    }

    unsigned k = 63u - (unsigned)__builtin_clzll(ns); /* 0..31 */
    unsigned sub;
    if (k >= 3u) {
        sub = (unsigned)((ns >> (k - 3u)) & (BB_HIST_SUB_BUCKETS - 1u));
    } else {
        /* Exact 1-ns placement for small values in [1, 7] */
        sub = (unsigned)((ns - (1ULL << k)) << (3u - k));
    }

    h->buckets[k * BB_HIST_SUB_BUCKETS + sub]++;
}

/* Inclusive lower edge of bucket idx (0..255). */
static inline uint64_t bb_hist_bucket_lo(unsigned idx) {
    unsigned k = idx / BB_HIST_SUB_BUCKETS;
    unsigned sub = idx % BB_HIST_SUB_BUCKETS;
    if (k == 0u) {
        return 0ULL; /* Covers 0 and 1 ns */
    }
    if (k >= 3u) {
        return (1ULL << k) + ((uint64_t)sub << (k - 3u));
    }
    return (1ULL << k) + ((uint64_t)sub >> (3u - k));
}

/* Exclusive upper edge of bucket idx (0..255). */
static inline uint64_t bb_hist_bucket_hi(unsigned idx) {
    unsigned k = idx / BB_HIST_SUB_BUCKETS;
    unsigned sub = idx % BB_HIST_SUB_BUCKETS;
    if (k == 0u) {
        return 2ULL; /* [0, 2) covers 0 and 1 ns */
    }
    if (k >= 3u) {
        return (1ULL << k) + ((uint64_t)(sub + 1u) << (k - 3u));
    }
    return (1ULL << k) + (((uint64_t)sub >> (3u - k)) + 1ULL);
}

/* Return quantile estimate (0.0 <= q <= 1.0) using bucket midpoint.
 * Returns 0 if empty; returns exact max_ns if quantile lands in overflow. */
static inline uint64_t bb_hist_quantile(const bb_latency_hist_t *h, double q) {
    if (h->count == 0ULL) {
        return 0ULL;
    }
    if (q <= 0.0) {
        return h->min_ns;
    }
    if (q >= 1.0) {
        return h->max_ns;
    }

    uint64_t target = (uint64_t)(q * (double)h->count);
    if (target == 0ULL) {
        target = 1ULL;
    }

    uint64_t cum = 0ULL;
    for (unsigned i = 0; i < BB_HIST_NUM_BUCKETS; i++) {
        cum += h->buckets[i];
        if (cum >= target) {
            uint64_t lo = bb_hist_bucket_lo(i);
            uint64_t hi = bb_hist_bucket_hi(i);
            uint64_t mid = lo + (hi - lo) / 2ULL;
            if (mid < h->min_ns) {
                return h->min_ns;
            }
            if (mid > h->max_ns) {
                return h->max_ns;
            }
            return mid;
        }
    }

    /* Landed in overflow_count */
    return h->max_ns;
}

#endif /* BB_LATENCY_HIST_H */
