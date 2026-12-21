#include "bb_parse.h"
#include "crc32c.h"
#include "recover_core.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s --dir <wal_dir> [--crash-tolerant] [--repair] [--dump-last N] [--json]\n",
            prog);
}

int main(int argc, char **argv) {
    const char *dir = NULL;
    bb_recover_mode_t mode = BB_RECOVER_STRICT;
    bool repair = false;
    bool json_out = true;
    size_t dump_last = 0u;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--dir") == 0 && i + 1 < argc) {
            dir = argv[++i];
        } else if (strcmp(argv[i], "--crash-tolerant") == 0) {
            mode = BB_RECOVER_CRASH_TOLERANT;
        } else if (strcmp(argv[i], "--strict") == 0) {
            mode = BB_RECOVER_STRICT;
        } else if (strcmp(argv[i], "--repair") == 0) {
            repair = true;
        } else if (strcmp(argv[i], "--dump-last") == 0 && i + 1 < argc) {
            if (!bb_parse_size(argv[++i], &dump_last, 0u, 1000000u)) {
                fprintf(stderr, "bb_recover: invalid --dump-last\n");
                return BB_EXIT_IO_ERR;
            }
        } else if (strcmp(argv[i], "--json") == 0) {
            json_out = true;
        } else {
            print_usage(argv[0]);
            return BB_EXIT_IO_ERR;
        }
    }

    if (dir == NULL || dir[0] == '\0') {
        print_usage(argv[0]);
        return BB_EXIT_IO_ERR;
    }

    bb_crc32c_init();

    bb_record_t *dump_buf = NULL;
    size_t dump_count = 0u;
    if (dump_last > 0u) {
        dump_buf = (bb_record_t *)calloc(dump_last, sizeof(*dump_buf));
        if (dump_buf == NULL) {
            perror("calloc");
            return BB_EXIT_IO_ERR;
        }
    }

    bb_recover_summary_t s;
    if (bb_recover_dir(dir, mode, repair, &s, dump_buf, dump_last, &dump_count) != 0) {
        fprintf(stderr, "bb_recover: I/O error on '%s': %s\n", dir, strerror(errno));
        free(dump_buf);
        return BB_EXIT_IO_ERR;
    }

    if (json_out) {
        printf("{\"exit_code\":%d,\"valid_records\":%llu,\"unique_telemetry_records\":%llu,"
               "\"pad_records\":%llu,\"truncated_bytes\":%llu,\"zero_tail_bytes\":%llu,"
               "\"discarded_tail_bytes\":%llu,\"discarded_records\":%llu,\"discarded_segments\":%llu,"
               "\"valid_after_discard\":%llu,\"crc_errors\":%llu,\"zero_holes\":%llu,\"seq_gaps\":%llu,\"missing_events\":%llu,"
               "\"dup_seqs\":%llu,\"epochs\":%llu,\"first_seq\":%llu,\"last_seq\":%llu,"
               "\"last_seg_id\":%u,\"last_epoch\":%llu,\"recovery_time_ms\":%.3f}\n",
               s.exit_code,
               (unsigned long long)s.valid_records,
               (unsigned long long)s.unique_telemetry_records,
               (unsigned long long)s.pad_records,
               (unsigned long long)s.truncated_bytes,
               (unsigned long long)s.zero_tail_bytes,
               (unsigned long long)s.discarded_tail_bytes,
               (unsigned long long)s.discarded_records,
               (unsigned long long)s.discarded_segments,
               (unsigned long long)s.valid_after_discard,
               (unsigned long long)s.crc_errors,
               (unsigned long long)s.zero_holes,
               (unsigned long long)s.seq_gaps,
               (unsigned long long)s.missing_events,
               (unsigned long long)s.dup_seqs,
               (unsigned long long)s.epochs,
               (unsigned long long)s.first_seq,
               (unsigned long long)s.last_seq,
               s.last_seg_id,
               (unsigned long long)s.last_epoch,
               s.recovery_time_ms);
    }

    if (dump_buf != NULL && dump_count > 0u) {
        for (size_t i = 0; i < dump_count; i++) {
            const bb_record_t *r = &dump_buf[i];
            printf("rec seq=%llu type=%u ts_ns=%llu speed_cmps=%u rpm=%u v_mv=%u temp_dc=%d crc=0x%08x\n",
                   (unsigned long long)r->seq,
                   r->event_type,
                   (unsigned long long)r->ts_mono_ns,
                   r->speed_cmps,
                   r->rpm,
                   r->voltage_mv,
                   r->temp_ddegc,
                   r->crc32c);
        }
    }

    free(dump_buf);
    return s.exit_code;
}
