#include "crc32c.h"
#include "recover_core.h"
#include "shm_ring.h"
#include "wal_io.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static void assert_true(int cond, const char *msg) {
    if (!cond) {
        fprintf(stderr, "FAIL: %s\n", msg);
        exit(1);
    }
}

static void make_rec(bb_record_t *r, uint64_t seq) {
    memset(r, 0, sizeof(*r));
    r->magic = BB_REC_MAGIC;
    r->event_type = BB_EVT_TELEM;
    r->seq = seq;
    r->ts_mono_ns = seq * 10000ULL;
    r->speed_cmps = (uint32_t)(seq * 2ULL);
    r->rpm = 3500u;
    r->voltage_mv = 14500u;
    r->temp_ddegc = 400;
    r->crc32c = bb_crc32c(r, 60u);
}

static void rm_dir_contents(const char *dir) {
    bb_seg_entry_t *entries = NULL;
    size_t count = 0u;
    if (bb_list_segments(dir, &entries, &count) == 0) {
        for (size_t i = 0; i < count; i++) {
            unlink(entries[i].path);
            char disc[560];
            if (bb_format_discarded_path(disc, sizeof(disc), dir, entries[i].segment_id) == 0) {
                unlink(disc);
            }
        }
        free(entries);
    }
    rmdir(dir);
}

static void fresh_dir(char *buf, size_t sz, const char *base, const char *tag) {
    snprintf(buf, sz, "%s/bb_trec_%s_%ld", base, tag, (long)getpid());
    rm_dir_contents(buf);
    assert_true(mkdir(buf, 0755) == 0, "mkdir test dir");
}

static void write_raw_file(const char *path, const void *data, size_t len) {
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    assert_true(fd >= 0, "open raw file");
    if (len > 0u) {
        assert_true(bb_write_all(fd, data, len) == 0, "write raw file");
    }
    close(fd);
}

static size_t get_file_size(const char *path) {
    struct stat st;
    assert_true(stat(path, &st) == 0, "stat file");
    return (size_t)st.st_size;
}

static void test_strict_clean_and_rotation(const char *base) {
    char dir[256];
    fresh_dir(dir, sizeof(dir), base, "clean");

    bb_wal_writer_cfg_t cfg = {
        .dir = dir,
        .max_seg_bytes = 4096u * 2u, /* 8 KiB -> 127 records per segment */
        .max_segments = 0u,
        .mode = BB_DUR_FDATASYNC_BATCH,
        .sync_ms = 50u,
        .start_seg_id = 1u,
        .ring_epoch = 100ULL,
        .prev_last_seq = 0ULL,
        .oracle_path = NULL
    };
    bb_wal_writer_t w;
    assert_true(bb_wal_writer_init(&w, &cfg) == 0, "writer init");
    assert_true(bb_wal_writer_open_next_seg(&w, 100ULL, 0ULL) == 0, "open seg 1");

    bb_record_t batch[64];
    uint64_t seq = 1ULL;
    for (int b = 0; b < 5; b++) {
        for (int i = 0; i < 64; i++) {
            make_rec(&batch[i], seq++);
        }
        assert_true(bb_wal_writer_append_batch(&w, batch, 64u, NULL, NULL) == 0, "append batch");
    }
    assert_true(bb_wal_writer_seal_current(&w, NULL) == 0, "seal");
    assert_true(w.seg_id >= 3u, "rotated to >= 3 segments");
    assert_true(w.seal_hist.count >= 3u, "seal fdatasync recorded separately");
    assert_true(w.write_ret_hist.count == 320ULL && w.commit_hist.count == 320ULL,
                "buffered rotation histogram counts == 320 committed");
    bb_wal_writer_destroy(&w);

    bb_recover_summary_t s;
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "recover");
    assert_true(s.exit_code == BB_EXIT_CLEAN, "STRICT clean exit 0");
    assert_true(s.valid_records == 320ULL && s.unique_telemetry_records == 320ULL, "320 recs");
    assert_true(s.crc_errors == 0ULL && s.zero_holes == 0ULL && s.dup_seqs == 0ULL && s.seq_gaps == 0ULL,
                "zero errors/dups/gaps");
    rm_dir_contents(dir);
    printf("PASS: STRICT clean multi-segment rotation & seal fdatasync\n");
}

static void test_epoch_handoff_and_prev_last_seq(const char *base) {
    char dir[256];
    fresh_dir(dir, sizeof(dir), base, "epoch");

    bb_wal_writer_cfg_t cfg = {
        .dir = dir,
        .max_seg_bytes = 65536u,
        .max_segments = 0u,
        .mode = BB_DUR_NONE,
        .sync_ms = 100u,
        .start_seg_id = 1u,
        .ring_epoch = 500ULL,
        .prev_last_seq = 0ULL,
        .oracle_path = NULL
    };
    bb_wal_writer_t w;
    assert_true(bb_wal_writer_init(&w, &cfg) == 0, "init");
    assert_true(bb_wal_writer_open_next_seg(&w, 500ULL, 0ULL) == 0, "open seg 1");

    bb_record_t batch[16];
    for (int i = 0; i < 16; i++) make_rec(&batch[i], (uint64_t)(i + 1));
    assert_true(bb_wal_writer_append_batch(&w, batch, 16u, NULL, NULL) == 0, "append epoch 500");

    /* Switch epoch — seals seg 1 (even in none mode!) and opens seg 2 with prev_last_seq=0 */
    assert_true(bb_wal_writer_switch_epoch(&w, 600ULL, NULL) == 0, "switch epoch");
    assert_true(w.seg_id == 2u && w.prev_last_seq == 0ULL, "seg 2 prev_last_seq == 0");
    assert_true(w.seal_hist.count == 1u, "seal fdatasync ran even in none mode");
    for (int i = 0; i < 10; i++) make_rec(&batch[i], (uint64_t)(i + 1));
    assert_true(bb_wal_writer_append_batch(&w, batch, 10u, NULL, NULL) == 0, "append epoch 600");
    assert_true(bb_wal_writer_seal_current(&w, NULL) == 0, "final seal");
    assert_true(w.write_ret_hist.count == 26ULL && w.commit_hist.count == 26ULL,
                "epoch switch histogram counts == 26 committed");
    bb_wal_writer_destroy(&w);

    bb_recover_summary_t s;
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "recover");
    assert_true(s.exit_code == BB_EXIT_CLEAN, "multi-epoch STRICT exit 0");
    assert_true(s.epochs == 2ULL && s.unique_telemetry_records == 26ULL && s.dup_seqs == 0ULL,
                "2 epochs, 26 unique, 0 dups");
    rm_dir_contents(dir);
    printf("PASS: epoch handoff, prev_last_seq=0, none-mode seal fdatasync\n");
}

static void test_empty_partial_header_and_sealed_bad_header(const char *base) {
    char dir[256];
    char p1[512], p2[512];
    bb_scan_result_t sr;
    bb_recover_summary_t s;

    /* 1. 0-byte last segment */
    fresh_dir(dir, sizeof(dir), base, "zero_seg");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    write_raw_file(p1, NULL, 0u);
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "0B recover");
    assert_true(s.exit_code == BB_EXIT_WARN && s.discarded_segments == 1ULL, "0B last -> exit 2");
    rm_dir_contents(dir);

    /* 2. Partial header (1..63 B) in last segment + --crash-tolerant --repair -> STRICT */
    fresh_dir(dir, sizeof(dir), base, "part_hdr");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    uint8_t partial[25];
    memset(partial, 0x42, sizeof(partial));
    write_raw_file(p1, partial, sizeof(partial));
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, false, &s, NULL, 0u, NULL) == 0, "report");
    assert_true(s.exit_code == BB_EXIT_WARN && s.discarded_tail_bytes == 25ULL, "partial hdr report");
    assert_true(get_file_size(p1) == 25u, "report-only must not truncate");
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, true, &s, NULL, 0u, NULL) == 0, "repair");
    char disc[512];
    bb_format_discarded_path(disc, sizeof(disc), dir, 1u);
    assert_true(get_file_size(disc) == 25u && get_file_size(p1) == 0u, "partial hdr backed up & truncated");
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "STRICT post");
    assert_true(s.exit_code == BB_EXIT_WARN, "STRICT post-repair exit 2 (never 3)");
    rm_dir_contents(dir);

    /* 3. Header-only (64 B valid, 0 records) last segment */
    fresh_dir(dir, sizeof(dir), base, "hdr_only");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    bb_seg_header_t hdr;
    bb_make_seg_header(&hdr, 1u, 1ULL, 0ULL, NULL);
    write_raw_file(p1, &hdr, sizeof(hdr));
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "hdr-only");
    assert_true(s.exit_code == BB_EXIT_WARN && s.valid_records == 0ULL, "hdr-only last -> exit 2");
    rm_dir_contents(dir);

    /* 4. Non-final 0-byte / partial-header / bad CRC segment -> exit 3 even in --crash-tolerant */
    fresh_dir(dir, sizeof(dir), base, "bad_sealed");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    bb_format_seg_path(p2, sizeof(p2), dir, 2u);
    write_raw_file(p1, NULL, 0u);
    bb_make_seg_header(&hdr, 2u, 1ULL, 0ULL, NULL);
    write_raw_file(p2, &hdr, sizeof(hdr));
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, false, &s, NULL, 0u, NULL) == 0, "sealed 0B");
    assert_true(s.exit_code == BB_EXIT_CORRUPT, "non-final 0B -> exit 3 even in crash-tolerant");
    /* Pure buffer check on non-final partial header */
    bb_recover_scan_ex(partial, sizeof(partial), BB_RECOVER_CRASH_TOLERANT, false, &sr);
    assert_true(sr.exit_code == BB_EXIT_CORRUPT, "non-final partial hdr -> exit 3");
    rm_dir_contents(dir);

    printf("PASS: 0-byte, partial-header (.wal.discarded), header-only, bad sealed segment\n");
}

static void test_tails_zero_holes_crc_and_repair(const char *base) {
    char dir[256];
    char p1[512], disc[512];
    bb_seg_header_t hdr;
    bb_record_t recs[6];
    uint8_t buf[64 + 6 * 64 + 19];

    bb_make_seg_header(&hdr, 1u, 10ULL, 0ULL, NULL);
    for (int i = 0; i < 6; i++) make_rec(&recs[i], (uint64_t)(i + 1));

    /* 1. Torn tail (19 trailing bytes) */
    fresh_dir(dir, sizeof(dir), base, "torn_tail");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    memcpy(buf, &hdr, 64);
    memcpy(buf + 64, recs, sizeof(recs));
    memset(buf + 64 + sizeof(recs), 0xAB, 19);
    write_raw_file(p1, buf, sizeof(buf));
    bb_recover_summary_t s;
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "torn STRICT");
    assert_true(s.exit_code == BB_EXIT_WARN && s.truncated_bytes == 19ULL && s.valid_records == 6ULL,
                "torn 19 B -> exit 2");
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, true, &s, NULL, 0u, NULL) == 0, "torn repair");
    assert_true(get_file_size(p1) == 64 + sizeof(recs), "torn tail truncated");
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0 &&
                s.exit_code == BB_EXIT_CLEAN, "post-repair clean exit 0");
    rm_dir_contents(dir);

    /* 2. All-zero byte run reaching EOF of last segment -> exit 2 (zero_tail_bytes) */
    fresh_dir(dir, sizeof(dir), base, "eof_zero");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    memset(buf + 64 + 4 * 64, 0, 2 * 64 + 19);
    write_raw_file(p1, buf, sizeof(buf));
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "eof zero");
    assert_true(s.exit_code == BB_EXIT_WARN && s.zero_tail_bytes == 2 * 64 + 19 &&
                s.zero_holes == 0ULL && s.valid_records == 4ULL, "EOF zero run -> exit 2, not zero_hole");
    rm_dir_contents(dir);

    /* 3. Mid-file zero_hole: STRICT -> exit 3, crash-tolerant --repair -> .wal.discarded -> STRICT exit 0 */
    fresh_dir(dir, sizeof(dir), base, "zero_hole");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    memcpy(buf, &hdr, 64);
    memcpy(buf + 64, recs, sizeof(recs));
    memset(buf + 64 + 2 * 64, 0, 64); /* zero slot #2 (seq 3) followed by valid seq 4..6 */
    size_t zh_len = 64 + sizeof(recs);
    write_raw_file(p1, buf, zh_len);

    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "zh STRICT");
    assert_true(s.exit_code == BB_EXIT_CORRUPT && s.zero_holes == 1ULL, "STRICT zero_hole -> exit 3");

    /* Crash-tolerant report-only does NOT modify file */
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, false, &s, NULL, 0u, NULL) == 0, "zh CT report");
    assert_true(s.exit_code == BB_EXIT_WARN && s.valid_records == 2ULL &&
                s.discarded_tail_bytes == 4 * 64 && s.discarded_records == 4ULL,
                "CT stops at first zero slot & counts rest as discarded");
    assert_true(get_file_size(p1) == zh_len, "report-only leaves file untouched");

    /* Crash-tolerant --repair copies discarded bytes to .wal.discarded, truncates, syncs */
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, true, &s, NULL, 0u, NULL) == 0, "zh CT repair");
    bb_format_discarded_path(disc, sizeof(disc), dir, 1u);
    assert_true(get_file_size(disc) == 4 * 64, ".wal.discarded has exact discarded bytes");
    assert_true(get_file_size(p1) == 64 + 2 * 64, "segment truncated to first bad offset");

    /* Subsequent STRICT MUST pass (0 or 2, never 3) */
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "zh post STRICT");
    assert_true(s.exit_code == BB_EXIT_CLEAN && s.valid_records == 2ULL && s.crc_errors == 0ULL && s.zero_holes == 0ULL,
                "post-repair STRICT exits 0");
    rm_dir_contents(dir);

    /* 4. Bad CRC in record #1: STRICT -> exit 3, crash-tolerant --repair -> .wal.discarded -> STRICT exit 0 */
    fresh_dir(dir, sizeof(dir), base, "bad_crc");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    memcpy(buf, &hdr, 64);
    memcpy(buf + 64, recs, sizeof(recs));
    buf[64 + 64 + 30] ^= 0x01u; /* flip 1 bit in slot #1 payload */
    write_raw_file(p1, buf, 64 + sizeof(recs));
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "crc STRICT");
    assert_true(s.exit_code == BB_EXIT_CORRUPT && s.crc_errors == 1ULL, "bad CRC -> exit 3");
    assert_true(bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, true, &s, NULL, 0u, NULL) == 0, "crc CT repair");
    bb_format_discarded_path(disc, sizeof(disc), dir, 1u);
    assert_true(get_file_size(disc) == 5 * 64 && get_file_size(p1) == 64 + 64, "crc backed up & truncated");
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0 &&
                s.exit_code == BB_EXIT_CLEAN && s.valid_records == 1ULL, "post-repair STRICT exit 0");
    rm_dir_contents(dir);

    /* 5. Duplicate sequence and gap tracking */
    fresh_dir(dir, sizeof(dir), base, "dup_gap");
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    make_rec(&recs[0], 1ULL);
    make_rec(&recs[1], 2ULL);
    make_rec(&recs[2], 2ULL); /* dup */
    make_rec(&recs[3], 5ULL); /* gap: missing 3, 4 (1 gap event, 2 missing) */
    memcpy(buf, &hdr, 64);
    memcpy(buf + 64, recs, 4 * 64);
    write_raw_file(p1, buf, 64 + 4 * 64);
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "dup_gap");
    assert_true(s.exit_code == BB_EXIT_WARN && s.unique_telemetry_records == 3ULL &&
                s.dup_seqs == 1ULL && s.seq_gaps == 1ULL && s.missing_events == 2ULL,
                "dup/gap/missing exact counts");
    rm_dir_contents(dir);

    printf("PASS: torn tail, EOF zero run, zero_hole, CRC flip, .wal.discarded repair->STRICT, dup/gap\n");
}

static void test_discard_scan_fields(void) {
    uint8_t clean[64 + 6 * 64];
    uint8_t buf[sizeof(clean) + 19];
    bb_seg_header_t hdr;
    bb_record_t rec;
    bb_scan_result_t r;

    bb_make_seg_header(&hdr, 1u, 10ULL, 0ULL, NULL);
    memcpy(clean, &hdr, 64);
    for (int i = 0; i < 6; i++) {
        make_rec(&rec, (uint64_t)(i + 1));
        memcpy(clean + 64 + i * 64, &rec, 64);
    }

    const bb_recover_mode_t modes[2] = { BB_RECOVER_STRICT, BB_RECOVER_CRASH_TOLERANT };
    for (int m = 0; m < 2; m++) {
        bb_recover_scan_ex(clean, sizeof(clean), modes[m], true, &r);
        assert_true(!r.first_bad_nonzero && r.valid_after_discard == 0ULL, "clean segment: nothing to discard");

        /* Slot 2 damaged, slots 3..5 still valid */
        memcpy(buf, clean, sizeof(clean));
        buf[64 + 2 * 64 + 30] ^= 0x01u;
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], true, &r);
        assert_true(r.first_bad_nonzero && r.valid_after_discard == 3ULL, "flipped byte, 3 valid after");
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], false, &r);
        assert_true(!r.first_bad_nonzero && r.valid_after_discard == 0ULL, "sealed segment is never discarded");

        memset(buf + 64 + 2 * 64, 0, 64);
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], true, &r);
        assert_true(!r.first_bad_nonzero && r.valid_after_discard == 3ULL, "zero hole, 3 valid after");

        /* Slots 2 and 4 damaged: only 3 and 5 count */
        memcpy(buf, clean, sizeof(clean));
        buf[64 + 2 * 64 + 30] ^= 0x01u;
        buf[64 + 4 * 64 + 30] ^= 0x01u;
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], true, &r);
        assert_true(r.first_bad_nonzero && r.valid_after_discard == 2ULL, "second bad slot is not counted");

        /* Last slot damaged, nothing after it */
        memcpy(buf, clean, sizeof(clean));
        buf[64 + 5 * 64 + 30] ^= 0x01u;
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], true, &r);
        assert_true(r.first_bad_nonzero && r.valid_after_discard == 0ULL, "flipped byte, none valid after");

        memset(buf + 64 + 5 * 64, 0, 64);
        bb_recover_scan_ex(buf, sizeof(clean), modes[m], true, &r);
        assert_true(!r.first_bad_nonzero && r.valid_after_discard == 0ULL, "zero tail, none valid after");

        /* Torn append: a partial slot at EOF */
        memcpy(buf, clean, sizeof(clean));
        memset(buf + sizeof(clean), 0xAB, 19);
        bb_recover_scan_ex(buf, sizeof(buf), modes[m], true, &r);
        assert_true(r.first_bad_nonzero && r.valid_after_discard == 0ULL, "torn tail, none valid after");
    }
    printf("PASS: discard scan fields (zero hole vs flipped byte, with and without valid records after)\n");
}

static void test_odirect_and_pad(const char *base) {
    char dir[256];
    fresh_dir(dir, sizeof(dir), base, "odirect");

    bb_wal_writer_cfg_t cfg = {
        .dir = dir,
        .max_seg_bytes = 65536u,
        .max_segments = 0u,
        .mode = BB_DUR_ODIRECT,
        .sync_ms = 50u,
        .start_seg_id = 1u,
        .ring_epoch = 999ULL,
        .prev_last_seq = 0ULL,
        .oracle_path = NULL
    };
    bb_wal_writer_t w;
    assert_true(bb_wal_writer_init(&w, &cfg) == 0, "odirect init");
    if (bb_wal_writer_open_next_seg(&w, 999ULL, 0ULL) != 0) {
        if (errno == EINVAL) {
            printf("SKIP: O_DIRECT returned EINVAL on %s (filesystem does not support O_DIRECT)\n", base);
            bb_wal_writer_destroy(&w);
            rm_dir_contents(dir);
            return;
        }
        fprintf(stderr, "FAIL: odirect open failed: %s\n", strerror(errno));
        exit(1);
    }

    /* Append 10 records (partial block 0: 1 header + 10 recs + 53 PADs = 4096 B) */
    bb_record_t batch[10];
    size_t ack = 999u;
    for (int i = 0; i < 10; i++) make_rec(&batch[i], (uint64_t)(i + 1));
    assert_true(bb_wal_writer_append_batch(&w, batch, 10u, &ack, NULL) == 0, "odirect append 10");
    /* CRITICAL: staged-only records MUST NOT be acknowledged! */
    assert_true(ack == 0u && w.staged_count == 10u && w.committed_records == 0ULL,
                "odirect staged records NOT acked before flush+sync");

    size_t seal_ack = 0u;
    assert_true(bb_wal_writer_seal_current(&w, &seal_ack) == 0, "odirect seal partial block 0");
    assert_true(seal_ack == 10u && w.staged_count == 0u && w.committed_records == 10ULL,
                "odirect seal acks exact 10 staged real records");
    assert_true(w.pad_records == 53ULL && w.bytes_written == 4096ULL, "block 0 written once with 53 PADs");

    /* Second segment: append 70 records (block 0: 63 recs flushed+synced; block 1: 7 recs staged) */
    assert_true(bb_wal_writer_open_next_seg(&w, 999ULL, 10ULL) == 0, "odirect open seg 2");
    bb_record_t b70[70];
    for (int i = 0; i < 70; i++) make_rec(&b70[i], (uint64_t)(11 + i));
    assert_true(bb_wal_writer_append_batch(&w, b70, 70u, &ack, NULL) == 0, "odirect append 70");
    assert_true(ack == 63u && w.staged_count == 7u && w.committed_records == 73ULL,
                "odirect acks 63 flushed+synced and keeps 7 staged");
    assert_true(bb_wal_writer_seal_current(&w, &seal_ack) == 0, "odirect seal seg 2");
    assert_true(seal_ack == 7u && w.staged_count == 0u && w.committed_records == 80ULL,
                "odirect seal acks remaining 7 records");
    assert_true(w.pad_records == 53ULL + 57ULL, "110 total PAD records");
    assert_true(w.write_ret_hist.count == 80ULL && w.commit_hist.count == 80ULL,
                "odirect histogram counts == 80 real records (PAD excluded)");
    size_t align = w.blk_align;
    bb_wal_writer_destroy(&w);

    bb_recover_summary_t s;
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "odirect recover");
    assert_true(s.exit_code == BB_EXIT_CLEAN, "odirect STRICT exit 0");
    assert_true(s.valid_records == 80ULL && s.unique_telemetry_records == 80ULL && s.pad_records == 110ULL,
                "odirect 80 valid + 110 PAD");
    rm_dir_contents(dir);
    printf("PASS: O_DIRECT append-only PAD + exact ack/hist (base=%s, blk_align=%zu, 80 valid + 110 PAD)\n", base, align);
}

static void test_odirect_partial_block_kill_replay(const char *base) {
    char dir[256];
    const char *shm_name = "/bb_trec_odirect_replay";
    fresh_dir(dir, sizeof(dir), base, "odirect_kill");

    bb_shm_ring_t *ring = bb_ring_create(shm_name, 5555ULL);
    assert_true(ring != NULL, "create ring");
    bb_record_t src[12];
    for (int i = 0; i < 12; i++) {
        make_rec(&src[i], (uint64_t)(i + 1));
        assert_true(bb_ring_push(ring, &src[i]), "push");
    }
    bb_ring_mark_done(ring);

    /* Writer #1 stages 12 records into O_DIRECT block 0, does NOT advance tail, then "dies". */
    bb_wal_writer_cfg_t cfg = {
        .dir = dir,
        .max_seg_bytes = 65536u,
        .max_segments = 0u,
        .mode = BB_DUR_ODIRECT,
        .sync_ms = 60000u, /* no time-based flush yet */
        .start_seg_id = 1u,
        .ring_epoch = 5555ULL,
        .prev_last_seq = 0ULL,
        .oracle_path = NULL
    };
    bb_wal_writer_t w1;
    assert_true(bb_wal_writer_init(&w1, &cfg) == 0, "w1 init");
    if (bb_wal_writer_open_next_seg(&w1, 5555ULL, 0ULL) != 0 && errno == EINVAL) {
        printf("SKIP: O_DIRECT replay test EINVAL on %s\n", base);
        bb_wal_writer_destroy(&w1);
        bb_ring_close(ring, shm_name);
        rm_dir_contents(dir);
        return;
    }
    bb_record_t peek[12];
    size_t n = bb_ring_peek_batch_offset(ring, 0u, peek, 12u);
    assert_true(n == 12u, "peek 12");
    size_t ack = 99u;
    assert_true(bb_wal_writer_append_batch(&w1, peek, n, &ack, NULL) == 0, "w1 stage 12");
    assert_true(ack == 0u && w1.staged_count == 12u, "tail NOT advanced for staged-only block");
    bb_ring_commit_tail(ring, ack);
    assert_true(bb_ring_size_approx(ring) == 12ULL, "all 12 still in SHM ring after stage");
    /* Simulate abrupt writer crash: destroy w1 without flushing/sealing! */
    bb_wal_writer_destroy(&w1);

    /* Remove the empty 0-byte seg 1 left behind (same as bb_writer startup contract) */
    char p1[512];
    bb_format_seg_path(p1, sizeof(p1), dir, 1u);
    assert_true(get_file_size(p1) == 0u, "unflushed odirect seg 1 is 0 bytes");
    unlink(p1);
    assert_true(bb_fsync_dir(dir) == 0, "fsync dir");

    /* Writer #2 restarts on same ring and replays all 12 records durably! */
    cfg.start_seg_id = 2u;
    bb_wal_writer_t w2;
    assert_true(bb_wal_writer_init(&w2, &cfg) == 0, "w2 init");
    assert_true(bb_wal_writer_open_next_seg(&w2, 5555ULL, 0ULL) == 0, "w2 open seg 2");
    n = bb_ring_peek_batch_offset(ring, 0u, peek, 12u);
    assert_true(n == 12u, "w2 peeks all 12 unacked records");
    assert_true(bb_wal_writer_append_batch(&w2, peek, n, &ack, NULL) == 0, "w2 stage 12");
    size_t seal_ack = 0u;
    assert_true(bb_wal_writer_seal_current(&w2, &seal_ack) == 0, "w2 seal");
    assert_true(ack + seal_ack == 12u, "w2 acks all 12");
    bb_ring_commit_tail(ring, ack + seal_ack);
    assert_true(bb_ring_size_approx(ring) == 0ULL, "ring empty after w2 seal");
    assert_true(w2.write_ret_hist.count == 12ULL && w2.commit_hist.count == 12ULL,
                "w2 hist counts == 12");
    bb_wal_writer_destroy(&w2);
    bb_ring_close(ring, shm_name);

    bb_recover_summary_t s;
    assert_true(bb_recover_dir(dir, BB_RECOVER_STRICT, false, &s, NULL, 0u, NULL) == 0, "recover");
    assert_true(s.exit_code == BB_EXIT_CLEAN && s.valid_records == 12ULL &&
                s.unique_telemetry_records == 12ULL && s.pad_records == 51ULL,
                "all 12 replayed & STRICT clean (51 PADs in block 0)");
    rm_dir_contents(dir);
    printf("PASS: O_DIRECT simulated partial-block replay (no process kill) (12/12 preserved, 0 lost)\n");
}

int main(int argc, char **argv) {
    /* Allow passing a real ext4 path on Pi (e.g. ./test_recover --odirect-dir /tmp) */
    const char *ram_base = "/dev/shm";
    const char *odirect_base = "/tmp";
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--odirect-dir") == 0 && i + 1 < argc) {
            odirect_base = argv[++i];
        } else if (strcmp(argv[i], "--ram-dir") == 0 && i + 1 < argc) {
            ram_base = argv[++i];
        }
    }

    struct stat st;
    if (stat(ram_base, &st) != 0) {
        ram_base = "/tmp";
    }

    bb_crc32c_init();
    test_strict_clean_and_rotation(ram_base);
    test_epoch_handoff_and_prev_last_seq(ram_base);
    test_empty_partial_header_and_sealed_bad_header(ram_base);
    test_tails_zero_holes_crc_and_repair(ram_base);
    test_discard_scan_fields();
    test_odirect_and_pad(odirect_base);
    test_odirect_partial_block_kill_replay(odirect_base);
    return 0;
}
