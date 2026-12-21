#include "crc32c.h"

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Simple bit-by-bit reference Castagnoli CRC-32C for independent verification. */
static uint32_t ref_crc32c(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc & 1u) ? ((crc >> 1) ^ 0x82F63B78u) : (crc >> 1);
        }
    }
    return ~crc;
}

static void fail(const char *msg, unsigned long long a, unsigned long long b) {
    fprintf(stderr, "FAIL: %s (got=0x%llx expected=0x%llx)\n", msg, a, b);
    exit(1);
}

int main(void) {
    bb_crc32c_init();

    bool hw_avail = bb_crc32c_hw_available();
    printf("crc32c: hw_available=%s active_mode=%d\n",
           hw_avail ? "true" : "false", (int)bb_crc32c_get_mode());

    /* 1. Standard known-answer test */
    const char *kat = "123456789";
    const uint32_t kat_expected = 0xE3069283u;
    if (bb_crc32c_sw(kat, 9) != kat_expected) {
        fail("KAT software", bb_crc32c_sw(kat, 9), kat_expected);
    }
    if (bb_crc32c_hw(kat, 9) != kat_expected) {
        fail("KAT hardware/fallback", bb_crc32c_hw(kat, 9), kat_expected);
    }
    if (bb_crc32c(kat, 9) != kat_expected) {
        fail("KAT active dispatch", bb_crc32c(kat, 9), kat_expected);
    }

#if defined(__aarch64__) && defined(__linux__)
    if (!hw_avail) {
        fprintf(stderr, "WARN: aarch64 host reports HWCAP_CRC32 unavailable\n");
    }
#endif

    /* 2. Empty input */
    if (bb_crc32c_sw("", 0) != 0u || bb_crc32c_hw("", 0) != 0u) {
        fail("empty input", bb_crc32c_sw("", 0), 0u);
    }

    /* 3. All sizes 0..4097 and misalignments 0..15 */
    uint8_t buf[4097 + 16];
    uint32_t state = 0x12345678u;
    for (size_t i = 0; i < sizeof(buf); i++) {
        state = state * 1664525u + 1013904223u;
        buf[i] = (uint8_t)(state >> 24);
    }

    for (size_t len = 0; len <= 4097; len++) {
        size_t align = len & 15u;
        const uint8_t *p = buf + align;
        uint32_t c_ref = ref_crc32c(p, len);
        uint32_t c_sw = bb_crc32c_sw(p, len);
        uint32_t c_hw = bb_crc32c_hw(p, len);
        if (c_sw != c_ref) {
            fail("SW != ref", c_sw, c_ref);
        }
        if (c_hw != c_sw) {
            fail("HW != SW", c_hw, c_sw);
        }
    }

    /* 4. Streaming incremental update across arbitrary chunk sizes */
    const size_t stream_len = 4097;
    uint32_t full_ref = ref_crc32c(buf, stream_len);
    size_t chunks[] = { 1, 3, 7, 8, 13, 64, 509, 1024 };
    for (size_t c = 0; c < sizeof(chunks) / sizeof(chunks[0]); c++) {
        size_t step = chunks[c];
        uint32_t sw = 0u;
        uint32_t hw = 0u;
        for (size_t off = 0; off < stream_len; off += step) {
            size_t n = (off + step <= stream_len) ? step : (stream_len - off);
            sw = bb_crc32c_sw_update(sw, buf + off, n);
            hw = bb_crc32c_hw_update(hw, buf + off, n);
        }
        if (sw != full_ref || hw != full_ref) {
            fail("streaming update mismatch", sw, full_ref);
        }
    }

    /* 5. Mode switching */
    if (bb_crc32c_set_mode(BB_CRC_SW) != 0 || bb_crc32c(kat, 9) != kat_expected) {
        fail("mode SW", bb_crc32c(kat, 9), kat_expected);
    }
    int hw_rc = bb_crc32c_set_mode(BB_CRC_HW);
    if (hw_avail && (hw_rc != 0 || bb_crc32c(kat, 9) != kat_expected)) {
        fail("mode HW failed despite hw_available=true", (unsigned long long)hw_rc, 0u);
    }
    if (!hw_avail && hw_rc == 0) {
        fail("mode HW succeeded despite hw_available=false", 0u, 1u);
    }
    (void)bb_crc32c_set_mode(BB_CRC_AUTO);

    printf("PASS: test_crc32c (KAT 0x%08X, sizes 0..4097, misalignments 0..15, streaming, sw==hw parity)\n",
           kat_expected);
    return 0;
}
