/*
 * LibFuzzer harness for bb_recover_scan_ex().
 *
 * Input framing:
 *   byte 0: control byte
 *     bits [1:0] -> number of segments (1..4)
 *     bit  [2]   -> 0 = BB_RECOVER_STRICT, 1 = BB_RECOVER_CRASH_TOLERANT (last seg)
 *     bits [7:3] -> reserved
 *   bytes 1..N: concatenated raw segment data (split into 1..4 segments)
 *
 * Invariants checked on every segment:
 *   1. Completes without crashing.
 *   2. No out-of-bounds memory access (enforced with ASan/UBSan).
 *   3. valid_records + pad_records + discarded_records <= seg_len / 64.
 *   4. Counters are deterministic across repeated calls with identical input.
 *   5. In effective STRICT mode (mode == STRICT or non-final segment), exit_code == 0
 *      is never returned if any header or record fails independent reference CRC-32C.
 */

#include "recover_core.h"
#include "wal_format.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define REF_CRC32C_POLY_REFLECTED 0x82F63B78u

/* Deliberately independent bitwise CRC-32C reference (does not use src/crc32c.c). */
static uint32_t ref_crc32c(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint32_t)data[i];
        for (int b = 0; b < 8; b++) {
            uint32_t mask = -(crc & 1u);
            crc = (crc >> 1) ^ (REF_CRC32C_POLY_REFLECTED & mask);
        }
    }
    return ~crc;
}

static uint32_t read_le32(const uint8_t *p) {
    return (uint32_t)p[0] |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static uint16_t read_le16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static void verify_reference_kat(void) {
    static bool checked = false;
    if (checked) {
        return;
    }
    static const uint8_t kat[9] = { '1', '2', '3', '4', '5', '6', '7', '8', '9' };
    if (ref_crc32c(kat, sizeof(kat)) != 0xE3069283u) {
        abort();
    }
    checked = true;
}

static bool results_equal(const bb_scan_result_t *a, const bb_scan_result_t *b) {
    return a->exit_code == b->exit_code &&
           a->header_valid == b->header_valid &&
           a->segment_id == b->segment_id &&
           a->ring_epoch == b->ring_epoch &&
           a->prev_last_seq == b->prev_last_seq &&
           a->valid_records == b->valid_records &&
           a->pad_records == b->pad_records &&
           a->truncated_bytes == b->truncated_bytes &&
           a->zero_tail_bytes == b->zero_tail_bytes &&
           a->discarded_tail_bytes == b->discarded_tail_bytes &&
           a->discarded_records == b->discarded_records &&
           a->discarded_segments == b->discarded_segments &&
           a->crc_errors == b->crc_errors &&
           a->zero_holes == b->zero_holes &&
           a->first_seq == b->first_seq &&
           a->last_seq == b->last_seq &&
           a->repair_offset == b->repair_offset &&
           a->needs_repair == b->needs_repair;
}

static void verify_strict_clean_oracle(const uint8_t *buf, size_t len) {
    if (len < BB_RECORD_SIZE || (len % BB_RECORD_SIZE) != 0u) {
        abort();
    }
    /* Segment header check */
    if (memcmp(buf, BB_SEG_MAGIC, BB_SEG_MAGIC_LEN) != 0) {
        abort();
    }
    if (read_le32(buf + 8u) != BB_FORMAT_VER || read_le32(buf + 12u) == 0u) {
        abort();
    }
    if (ref_crc32c(buf, 60u) != read_le32(buf + 60u)) {
        abort();
    }

    /* Record slot checks */
    for (size_t off = BB_RECORD_SIZE; off < len; off += BB_RECORD_SIZE) {
        const uint8_t *slot = buf + off;
        uint32_t magic = read_le32(slot);
        uint16_t evt = read_le16(slot + 4u);
        if (magic != BB_REC_MAGIC) {
            abort();
        }
        if (evt < BB_EVT_TELEM || evt > BB_EVT_PAD) {
            abort();
        }
        if (ref_crc32c(slot, 60u) != read_le32(slot + 60u)) {
            abort();
        }
    }
}

static void check_segment(const uint8_t *seg,
                          size_t seg_len,
                          bb_recover_mode_t mode,
                          bool is_last) {
    bb_scan_result_t r1;
    bb_scan_result_t r2;

    bb_recover_scan_ex(seg, seg_len, mode, is_last, &r1);
    bb_recover_scan_ex(seg, seg_len, mode, is_last, &r2);

    /* Invariant 3: capacity bound */
    size_t max_slots = seg_len / BB_RECORD_SIZE;
    if (r1.valid_records > max_slots ||
        r1.pad_records > max_slots ||
        r1.discarded_records > max_slots ||
        r1.valid_records + r1.pad_records + r1.discarded_records > max_slots) {
        abort();
    }

    /* Invariant 4: deterministic counters */
    if (!results_equal(&r1, &r2)) {
        abort();
    }

    /* Invariant 5: STRICT clean never accepts invalid CRC/header/record */
    bool eff_strict = (!is_last) || (mode == BB_RECOVER_STRICT);
    if (eff_strict && r1.exit_code == BB_EXIT_CLEAN) {
        verify_strict_clean_oracle(seg, seg_len);
    }
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    verify_reference_kat();

    if (size == 0u) {
        check_segment(data, 0u, BB_RECOVER_STRICT, true);
        return 0;
    }

    uint8_t ctrl = data[0];
    const uint8_t *payload = data + 1u;
    size_t plen = size - 1u;

    size_t nsegs = 1u + (size_t)(ctrl & 0x03u); /* 1..4 */
    bb_recover_mode_t mode = ((ctrl & 0x04u) != 0u)
                                 ? BB_RECOVER_CRASH_TOLERANT
                                 : BB_RECOVER_STRICT;

    if (nsegs == 1u) {
        check_segment(payload, plen, mode, true);
        return 0;
    }

    /* Split payload across 2..4 segments; align intermediate boundaries to 64 B when possible. */
    size_t base = plen / nsegs;
    if (plen >= nsegs * BB_RECORD_SIZE) {
        base = (base / BB_RECORD_SIZE) * BB_RECORD_SIZE;
        if (base == 0u) {
            base = BB_RECORD_SIZE;
        }
    }

    size_t off = 0u;
    for (size_t i = 0u; i < nsegs; i++) {
        bool is_last = (i + 1u == nsegs);
        size_t seg_len;
        if (is_last || off >= plen) {
            seg_len = (plen > off) ? (plen - off) : 0u;
        } else {
            seg_len = (off + base <= plen) ? base : (plen - off);
        }
        check_segment(payload + off, seg_len, mode, is_last);
        off += seg_len;
    }
    return 0;
}
