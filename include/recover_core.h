#ifndef BB_RECOVER_CORE_H
#define BB_RECOVER_CORE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "bb_config.h"
#include "wal_format.h"

/* Result for a single in-memory segment scan (pure function, used by bb_recover and libFuzzer). */
typedef struct {
    int      exit_code;              /* BB_EXIT_CLEAN (0), BB_EXIT_WARN (2), BB_EXIT_CORRUPT (3) */
    bool     header_valid;
    uint32_t segment_id;
    uint64_t ring_epoch;
    uint64_t prev_last_seq;
    uint64_t valid_records;          /* non-PAD valid records in this segment */
    uint64_t pad_records;            /* valid BB_EVT_PAD records in this segment */
    uint64_t truncated_bytes;        /* 1..63 trailing bytes (or partial header in STRICT) */
    uint64_t zero_tail_bytes;        /* all-zero byte run reaching EOF (STRICT) */
    uint64_t discarded_tail_bytes;   /* bytes from first bad/zero offset to EOF (crash-tolerant) */
    uint64_t discarded_records;      /* floor(discarded_tail_bytes / 64) */
    uint64_t discarded_segments;     /* 1 if 0-byte / partial-header last segment */
    uint64_t crc_errors;
    uint64_t zero_holes;
    uint64_t first_seq;
    uint64_t last_seq;
    size_t   repair_offset;          /* byte offset to truncate at (for --repair) */
    bool     needs_repair;
    /* Final segment only, in both modes: what crash-tolerant repair would remove. */
    uint64_t valid_after_discard;    /* CRC-valid slots (PAD included) after the first invalid slot */
    bool     first_bad_nonzero;      /* first invalid slot holds data, so it is not a zero hole */
} bb_scan_result_t;

/* Pure single-segment scanner (safe on arbitrary bytes and lengths, zero allocations).
 * Assumes this buffer is the LAST segment when mode == BB_RECOVER_CRASH_TOLERANT or is_last==true. */
void bb_recover_scan(const uint8_t *buf,
                     size_t len,
                     bb_recover_mode_t mode,
                     bb_scan_result_t *result);

/* Extended version specifying whether the segment is the final (active) segment. */
void bb_recover_scan_ex(const uint8_t *buf,
                        size_t len,
                        bb_recover_mode_t mode,
                        bool is_last,
                        bb_scan_result_t *result);

/* Aggregate report across all segments in a directory. */
typedef struct {
    int      exit_code;
    uint64_t valid_records;
    uint64_t unique_telemetry_records;
    uint64_t pad_records;
    uint64_t truncated_bytes;
    uint64_t zero_tail_bytes;
    uint64_t discarded_tail_bytes;
    uint64_t discarded_records;
    uint64_t discarded_segments;
    uint64_t crc_errors;
    uint64_t zero_holes;
    uint64_t seq_gaps;
    uint64_t missing_events;
    uint64_t dup_seqs;
    uint64_t epochs;
    uint64_t first_seq;
    uint64_t last_seq;
    uint32_t last_seg_id;
    uint64_t last_epoch;
    uint64_t valid_after_discard;
    bool     first_bad_nonzero;      /* from the final segment */
    uint64_t repair_offset;          /* from the final segment */
    char     discarded_path[512];    /* backup written by this repair, or empty */
    double   recovery_time_ms;
} bb_recover_summary_t;

/* Recover an entire WAL directory.
 * If repair == true:
 *   - In BB_RECOVER_CRASH_TOLERANT mode, copies discarded bytes of the last segment to
 *     bb_seg_<id>.wal.discarded, truncates to repair_offset, fdatasyncs, and fsyncs dir.
 *   - In BB_RECOVER_STRICT mode, truncates torn/zero tails on the last segment, fdatasyncs, fsyncs dir.
 * Optionally fills last_recs[0..dump_cap-1] (ring of last non-PAD records) if dump_cap > 0. */
int bb_recover_dir(const char *dir,
                   bb_recover_mode_t mode,
                   bool repair,
                   bb_recover_summary_t *summary,
                   bb_record_t *last_recs,
                   size_t dump_cap,
                   size_t *out_dump_count);

#endif /* BB_RECOVER_CORE_H */
