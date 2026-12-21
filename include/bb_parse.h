#ifndef BB_PARSE_H
#define BB_PARSE_H

#include <errno.h>
#include <limits.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

/* Strict base-10 unsigned 64-bit parser.
 * Rejects NULL, empty, leading whitespace, signs (+/-), trailing garbage, ERANGE, and > max_val. */
static inline bool bb_parse_u64(const char *s, uint64_t *out, uint64_t min_val, uint64_t max_val) {
    if (s == NULL || s[0] == '\0' || s[0] < '0' || s[0] > '9') {
        return false;
    }
    char *end = NULL;
    errno = 0;
    unsigned long long val = strtoull(s, &end, 10);
    if (errno == ERANGE || end == s || end == NULL || *end != '\0') {
        return false;
    }
    if ((uint64_t)val < min_val || (uint64_t)val > max_val) {
        return false;
    }
    *out = (uint64_t)val;
    return true;
}

static inline bool bb_parse_u32(const char *s, uint32_t *out, uint32_t min_val, uint32_t max_val) {
    uint64_t tmp = 0ULL;
    if (!bb_parse_u64(s, &tmp, (uint64_t)min_val, (uint64_t)max_val)) {
        return false;
    }
    *out = (uint32_t)tmp;
    return true;
}

static inline bool bb_parse_size(const char *s, size_t *out, size_t min_val, size_t max_val) {
    uint64_t tmp = 0ULL;
    if (!bb_parse_u64(s, &tmp, (uint64_t)min_val, (uint64_t)max_val)) {
        return false;
    }
    *out = (size_t)tmp;
    return true;
}

static inline bool bb_parse_cpu(const char *s, int *out) {
    uint64_t tmp = 0ULL;
    if (!bb_parse_u64(s, &tmp, 0ULL, (uint64_t)INT_MAX)) {
        return false;
    }
    *out = (int)tmp;
    return true;
}

/* Strict finite positive double parser (rejects NaN, Inf, <= 0, whitespace, trailing garbage). */
static inline bool bb_parse_pos_double(const char *s, double *out) {
    if (s == NULL || s[0] == '\0') {
        return false;
    }
    if (!((s[0] >= '0' && s[0] <= '9') || s[0] == '.')) {
        return false;
    }
    char *end = NULL;
    errno = 0;
    double val = strtod(s, &end);
    if (errno == ERANGE || end == s || end == NULL || *end != '\0') {
        return false;
    }
    if (!isfinite(val) || val <= 0.0) {
        return false;
    }
    *out = val;
    return true;
}

#endif /* BB_PARSE_H */
