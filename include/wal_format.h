#ifndef BB_WAL_FORMAT_H
#define BB_WAL_FORMAT_H

#include <stddef.h>
#include <stdint.h>

#if defined(__BYTE_ORDER__) && (__BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__)
#error "wal_format.h requires a little-endian host"
#endif

#define BB_SEG_MAGIC         "BBWAL001"
#define BB_SEG_MAGIC_LEN     8u
#define BB_REC_MAGIC         0x42425231u /* mnemonic "BBR1"; LE bytes 31 52 42 42 ("1RBB") */
#define BB_FORMAT_VER        1u
#define BB_SECTOR_ALIGN      4096u
#define BB_RECORD_SIZE       64u
#define BB_RECORDS_PER_BLOCK 64u
#define BB_DEFAULT_SEG_BYTES (16u * 1024u * 1024u)
#define BB_MAX_SEG_RECORDS   (4096u * 64u - 1u) /* default only (16 MiB); bb_recover ignores this */

enum {
    BB_EVT_TELEM     = 1,
    BB_EVT_FAULT     = 2,
    BB_EVT_MARKER    = 3,
    BB_EVT_HEARTBEAT = 4,
    BB_EVT_PAD       = 5 /* valid-CRC alignment filler for odirect partial blocks */
};

enum {
    BB_FLAG_FAULT_ACTIVE = (1u << 0),
    BB_FLAG_CLOCK_RESYNC = (1u << 1)
};

typedef struct {
    char     magic[8];          /* 0..7   "BBWAL001" */
    uint32_t version;           /* 8..11  BB_FORMAT_VER (fixes record_size = 64) */
    uint32_t segment_id;        /* 12..15 monotonic 1, 2, 3, ... (sole segment ordering key) */
    uint64_t ring_epoch;        /* 16..23 producer session epoch (inequality check only) */
    uint64_t prev_last_seq;     /* 24..31 last non-PAD seq of prior seg in the same ring_epoch, else 0 */
    uint64_t created_real_ns;   /* 32..39 CLOCK_REALTIME ns (informational only; may step) */
    uint8_t  boot_id[16];       /* 40..55 binary UUID from /proc/sys/kernel/random/boot_id */
    uint32_t reserved;          /* 56..59 zero-padded (no clean-close flag; block 0 write-once) */
    uint32_t header_crc32c;     /* 60..63 CRC-32C over bytes [0..59] */
} bb_seg_header_t;

_Static_assert(sizeof(bb_seg_header_t) == 64, "segment header must be 64 bytes");
_Static_assert(offsetof(bb_seg_header_t, magic) == 0, "seg hdr magic offset");
_Static_assert(offsetof(bb_seg_header_t, version) == 8, "seg hdr version offset");
_Static_assert(offsetof(bb_seg_header_t, segment_id) == 12, "seg hdr segment_id offset");
_Static_assert(offsetof(bb_seg_header_t, ring_epoch) == 16, "seg hdr ring_epoch offset");
_Static_assert(offsetof(bb_seg_header_t, prev_last_seq) == 24, "seg hdr prev_last_seq offset");
_Static_assert(offsetof(bb_seg_header_t, created_real_ns) == 32, "seg hdr created_real_ns offset");
_Static_assert(offsetof(bb_seg_header_t, boot_id) == 40, "seg hdr boot_id offset");
_Static_assert(offsetof(bb_seg_header_t, reserved) == 56, "seg hdr reserved offset");
_Static_assert(offsetof(bb_seg_header_t, header_crc32c) == 60, "seg hdr header_crc32c offset");

typedef struct {
    uint32_t magic;             /* 0..3   BB_REC_MAGIC */
    uint16_t event_type;        /* 4..5   BB_EVT_* (1..5; 5 = PAD) */
    uint16_t flags;             /* 6..7   bit 0: fault active, bit 1: clock resync */
    uint64_t seq;               /* 8..15  +1 per offered event (0 for BB_EVT_PAD) */
    uint64_t ts_mono_ns;        /* 16..23 CLOCK_MONOTONIC ns (scoped by boot_id) */
    /* 36-byte fixed drone/vehicle telemetry payload (zeroed for BB_EVT_PAD) */
    int32_t  accel_mg[3];       /* 24..35 X, Y, Z in milli-g */
    int32_t  gyro_mdps[3];      /* 36..47 X, Y, Z in milli-deg/s */
    uint32_t speed_cmps;        /* 48..51 speed in cm/s */
    uint16_t rpm;               /* 52..53 engine/motor RPM */
    uint16_t voltage_mv;        /* 54..55 bus/battery mV */
    int16_t  temp_ddegc;        /* 56..57 temperature in 0.1 C */
    uint16_t status_bits;       /* 58..59 subsystem status/fault mask */
    uint32_t crc32c;            /* 60..63 CRC-32C over bytes [0..59] */
} bb_record_t;

_Static_assert(sizeof(bb_record_t) == 64, "record must be 64 bytes");
_Static_assert(offsetof(bb_record_t, magic) == 0, "record magic offset");
_Static_assert(offsetof(bb_record_t, event_type) == 4, "record event_type offset");
_Static_assert(offsetof(bb_record_t, flags) == 6, "record flags offset");
_Static_assert(offsetof(bb_record_t, seq) == 8, "record seq offset");
_Static_assert(offsetof(bb_record_t, ts_mono_ns) == 16, "record ts_mono_ns offset");
_Static_assert(offsetof(bb_record_t, accel_mg) == 24, "record accel_mg offset");
_Static_assert(offsetof(bb_record_t, gyro_mdps) == 36, "record gyro_mdps offset");
_Static_assert(offsetof(bb_record_t, speed_cmps) == 48, "record speed_cmps offset");
_Static_assert(offsetof(bb_record_t, rpm) == 52, "record rpm offset");
_Static_assert(offsetof(bb_record_t, voltage_mv) == 54, "record voltage_mv offset");
_Static_assert(offsetof(bb_record_t, temp_ddegc) == 56, "record temp_ddegc offset");
_Static_assert(offsetof(bb_record_t, status_bits) == 58, "record status_bits offset");
_Static_assert(offsetof(bb_record_t, crc32c) == 60, "record crc32c offset");

#endif /* BB_WAL_FORMAT_H */
