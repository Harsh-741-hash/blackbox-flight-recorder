#include "crc32c.h"

#include <pthread.h>
#include <stdatomic.h>

#if defined(__aarch64__) && defined(__linux__)
#include <arm_acle.h>
#include <sys/auxv.h>
#ifndef HWCAP_CRC32
#define HWCAP_CRC32 (1UL << 7)
#endif
#endif

#define BB_CRC32C_POLY_REFLECTED 0x82F63B78u

static uint32_t g_crc_table[8][256];
static pthread_once_t g_crc_once = PTHREAD_ONCE_INIT;
static _Atomic bool g_hw_available = false;
static _Atomic int g_active_mode = BB_CRC_SW;

static void init_tables_and_caps(void) {
    for (uint32_t i = 0; i < 256u; i++) {
        uint32_t c = i;
        for (int b = 0; b < 8; b++) {
            c = (c & 1u) ? ((c >> 1) ^ BB_CRC32C_POLY_REFLECTED) : (c >> 1);
        }
        g_crc_table[0][i] = c;
    }
    for (int t = 1; t < 8; t++) {
        for (uint32_t i = 0; i < 256u; i++) {
            uint32_t c = g_crc_table[t - 1][i];
            g_crc_table[t][i] = (c >> 8) ^ g_crc_table[0][c & 0xFFu];
        }
    }

    bool has_hw = false;
#if defined(__aarch64__) && defined(__linux__)
    unsigned long hwcap = getauxval(AT_HWCAP);
    has_hw = (hwcap & HWCAP_CRC32) != 0UL;
#endif
    atomic_store_explicit(&g_hw_available, has_hw, memory_order_release);
    atomic_store_explicit(&g_active_mode, has_hw ? BB_CRC_HW : BB_CRC_SW, memory_order_release);
}

void bb_crc32c_init(void) {
    (void)pthread_once(&g_crc_once, init_tables_and_caps);
}

bool bb_crc32c_hw_available(void) {
    bb_crc32c_init();
    return atomic_load_explicit(&g_hw_available, memory_order_acquire);
}

int bb_crc32c_set_mode(bb_crc_mode_t mode) {
    bb_crc32c_init();
    bool has_hw = atomic_load_explicit(&g_hw_available, memory_order_acquire);
    switch (mode) {
    case BB_CRC_AUTO:
        atomic_store_explicit(&g_active_mode, has_hw ? BB_CRC_HW : BB_CRC_SW, memory_order_release);
        return 0;
    case BB_CRC_SW:
        atomic_store_explicit(&g_active_mode, BB_CRC_SW, memory_order_release);
        return 0;
    case BB_CRC_HW:
        if (!has_hw) {
            return -1;
        }
        atomic_store_explicit(&g_active_mode, BB_CRC_HW, memory_order_release);
        return 0;
    default:
        return -1;
    }
}

bb_crc_mode_t bb_crc32c_get_mode(void) {
    bb_crc32c_init();
    return (bb_crc_mode_t)atomic_load_explicit(&g_active_mode, memory_order_acquire);
}

uint32_t bb_crc32c_sw_update(uint32_t prev_crc, const void *data, size_t len) {
    bb_crc32c_init();
    const uint8_t *p = (const uint8_t *)data;
    uint32_t crc = ~prev_crc;

    /* slice-by-8 reads 8 aligned bytes at a time. */
    while (len > 0 && (((uintptr_t)p & 7u) != 0u)) {
        crc = g_crc_table[0][(crc ^ *p++) & 0xFFu] ^ (crc >> 8);
        len--;
    }

    while (len >= 8u) {
        uint32_t lo;
        uint32_t hi;
        __builtin_memcpy(&lo, p, sizeof(lo));
        __builtin_memcpy(&hi, p + 4, sizeof(hi));
        lo ^= crc;
        crc = g_crc_table[7][lo & 0xFFu] ^
              g_crc_table[6][(lo >> 8) & 0xFFu] ^
              g_crc_table[5][(lo >> 16) & 0xFFu] ^
              g_crc_table[4][(lo >> 24) & 0xFFu] ^
              g_crc_table[3][hi & 0xFFu] ^
              g_crc_table[2][(hi >> 8) & 0xFFu] ^
              g_crc_table[1][(hi >> 16) & 0xFFu] ^
              g_crc_table[0][(hi >> 24) & 0xFFu];
        p += 8;
        len -= 8;
    }

    while (len > 0) {
        crc = g_crc_table[0][(crc ^ *p++) & 0xFFu] ^ (crc >> 8);
        len--;
    }

    return ~crc;
}

uint32_t bb_crc32c_sw(const void *data, size_t len) {
    return bb_crc32c_sw_update(0u, data, len);
}

#if defined(__aarch64__) && defined(__linux__)
__attribute__((target("+crc")))
static uint32_t crc32c_arm64_update(uint32_t prev_crc, const void *data, size_t len) {
    const uint8_t *p = (const uint8_t *)data;
    uint32_t crc = ~prev_crc;

    while (len > 0 && (((uintptr_t)p & 7u) != 0u)) {
        crc = __crc32cb(crc, *p++);
        len--;
    }

    while (len >= 8u) {
        uint64_t w;
        __builtin_memcpy(&w, p, sizeof(w));
        crc = __crc32cd(crc, w);
        p += 8;
        len -= 8;
    }

    if (len >= 4u) {
        uint32_t w;
        __builtin_memcpy(&w, p, sizeof(w));
        crc = __crc32cw(crc, w);
        p += 4;
        len -= 4;
    }

    if (len >= 2u) {
        uint16_t h;
        __builtin_memcpy(&h, p, sizeof(h));
        crc = __crc32ch(crc, h);
        p += 2;
        len -= 2;
    }

    if (len > 0) {
        crc = __crc32cb(crc, *p);
    }

    return ~crc;
}
#endif

uint32_t bb_crc32c_hw_update(uint32_t prev_crc, const void *data, size_t len) {
    bb_crc32c_init();
#if defined(__aarch64__) && defined(__linux__)
    if (atomic_load_explicit(&g_hw_available, memory_order_acquire)) {
        return crc32c_arm64_update(prev_crc, data, len);
    }
#endif
    return bb_crc32c_sw_update(prev_crc, data, len);
}

uint32_t bb_crc32c_hw(const void *data, size_t len) {
    return bb_crc32c_hw_update(0u, data, len);
}

uint32_t bb_crc32c_update(uint32_t prev_crc, const void *data, size_t len) {
    bb_crc32c_init();
#if defined(__aarch64__) && defined(__linux__)
    if (atomic_load_explicit(&g_active_mode, memory_order_acquire) == BB_CRC_HW) {
        return crc32c_arm64_update(prev_crc, data, len);
    }
#endif
    return bb_crc32c_sw_update(prev_crc, data, len);
}

uint32_t bb_crc32c(const void *data, size_t len) {
    return bb_crc32c_update(0u, data, len);
}
