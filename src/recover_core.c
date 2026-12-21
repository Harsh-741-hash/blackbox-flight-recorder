#include "recover_core.h"
#include "crc32c.h"
#include "wal_io.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static uint64_t mono_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0ULL;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static bool is_all_zero(const uint8_t *p, size_t n) {
    for (size_t i = 0; i < n; i++) {
        if (p[i] != 0u) {
            return false;
        }
    }
    return true;
}

static bool valid_header(const uint8_t *buf, size_t len, bb_seg_header_t *out_hdr) {
    if (len < sizeof(bb_seg_header_t)) {
        return false;
    }
    bb_seg_header_t hdr;
    memcpy(&hdr, buf, sizeof(hdr));
    if (memcmp(hdr.magic, BB_SEG_MAGIC, BB_SEG_MAGIC_LEN) != 0) {
        return false;
    }
    if (hdr.version != BB_FORMAT_VER || hdr.segment_id == 0u) {
        return false;
    }
    uint32_t expected_crc = bb_crc32c(buf, 60u);
    if (hdr.header_crc32c != expected_crc) {
        return false;
    }
    if (out_hdr != NULL) {
        *out_hdr = hdr;
    }
    return true;
}

static bool valid_event_type(uint16_t t) {
    return t >= BB_EVT_TELEM && t <= BB_EVT_PAD;
}

static bool valid_record_slot(const uint8_t *slot, bb_record_t *out_rec) {
    bb_record_t rec;
    memcpy(&rec, slot, sizeof(rec));
    if (rec.magic != BB_REC_MAGIC || !valid_event_type(rec.event_type)) {
        return false;
    }
    uint32_t expected_crc = bb_crc32c(slot, 60u);
    if (rec.crc32c != expected_crc) {
        return false;
    }
    if (out_rec != NULL) {
        *out_rec = rec;
    }
    return true;
}

/* Fill the fields that describe the region crash-tolerant repair would remove.
 * off is the first invalid slot. */
static void note_discard(const uint8_t *buf, size_t len, size_t off, bb_scan_result_t *res) {
    size_t slot_len = (len - off < BB_RECORD_SIZE) ? (len - off) : BB_RECORD_SIZE;
    res->first_bad_nonzero = !is_all_zero(buf + off, slot_len);
    for (size_t next = off + slot_len; len - next >= BB_RECORD_SIZE; next += BB_RECORD_SIZE) {
        if (valid_record_slot(buf + next, NULL)) {
            res->valid_after_discard++;
        }
    }
}

static void raise_exit(int *code, int new_code) {
    if (new_code > *code) {
        *code = new_code;
    }
}

void bb_recover_scan_ex(const uint8_t *buf,
                        size_t len,
                        bb_recover_mode_t mode,
                        bool is_last,
                        bb_scan_result_t *res) {
    memset(res, 0, sizeof(*res));
    res->exit_code = BB_EXIT_CLEAN;
    res->repair_offset = len;

    /* Sealed (non-final) segments ALWAYS use STRICT rules. */
    bb_recover_mode_t eff_mode = is_last ? mode : BB_RECOVER_STRICT;

    /* Empty segment */
    if (len == 0u) {
        if (is_last) {
            res->discarded_segments = 1u;
            res->exit_code = BB_EXIT_WARN;
        } else {
            res->crc_errors = 1u;
            res->exit_code = BB_EXIT_CORRUPT;
        }
        return;
    }

    /* Partial header (1..63 bytes) */
    if (len < sizeof(bb_seg_header_t)) {
        if (is_last) {
            note_discard(buf, len, 0u, res);
            res->discarded_segments = 1u;
            if (eff_mode == BB_RECOVER_CRASH_TOLERANT) {
                res->discarded_tail_bytes = len;
            } else {
                res->truncated_bytes = len;
            }
            res->repair_offset = 0u;
            res->needs_repair = true;
            res->exit_code = BB_EXIT_WARN;
        } else {
            res->crc_errors = 1u;
            res->exit_code = BB_EXIT_CORRUPT;
        }
        return;
    }

    /* Full 64-byte header check */
    bb_seg_header_t hdr;
    if (!valid_header(buf, len, &hdr)) {
        /* A damaged nonzero header is corrupt in both modes, so nothing would be removed. */
        if (is_last && is_all_zero(buf, sizeof(bb_seg_header_t))) {
            note_discard(buf, len, 0u, res);
        }
        if (is_last && eff_mode == BB_RECOVER_CRASH_TOLERANT && is_all_zero(buf, sizeof(bb_seg_header_t))) {
            res->discarded_segments = 1u;
            res->discarded_tail_bytes = len;
            res->discarded_records = (len >= 64u) ? ((len - 64u) / 64u) : 0u;
            res->repair_offset = 0u;
            res->needs_repair = true;
            res->exit_code = BB_EXIT_WARN;
            return;
        }
        res->crc_errors = 1u;
        res->exit_code = BB_EXIT_CORRUPT;
        return;
    }

    res->header_valid = true;
    res->segment_id = hdr.segment_id;
    res->ring_epoch = hdr.ring_epoch;
    res->prev_last_seq = hdr.prev_last_seq;

    /* Header-only (64 B, 0 records) */
    if (len == sizeof(bb_seg_header_t)) {
        if (is_last) {
            res->exit_code = BB_EXIT_WARN;
        }
        return;
    }

    size_t body_off = sizeof(bb_seg_header_t);
    size_t full_end = body_off + ((len - body_off) / BB_RECORD_SIZE) * BB_RECORD_SIZE;
    size_t tail_rem = len - full_end;

    size_t off = body_off;
    bool discard_noted = false;
    while (off < full_end) {
        const uint8_t *slot = buf + off;

        if (is_all_zero(slot, BB_RECORD_SIZE)) {
            if (is_last && !discard_noted) {
                note_discard(buf, len, off, res);
                discard_noted = true;
            }
            if (eff_mode == BB_RECOVER_CRASH_TOLERANT) {
                res->discarded_tail_bytes = len - off;
                res->discarded_records = (len - off) / BB_RECORD_SIZE;
                res->repair_offset = off;
                res->needs_repair = true;
                raise_exit(&res->exit_code, BB_EXIT_WARN);
                return;
            }
            /* STRICT: all-zero run reaching EOF of last segment is a torn/unsynced tail (exit 2).
             * All-zero slot followed by any non-zero byte (or in non-final seg) is zero_hole (exit 3). */
            if (is_last && is_all_zero(slot, len - off)) {
                res->zero_tail_bytes = len - off;
                res->repair_offset = off;
                res->needs_repair = true;
                raise_exit(&res->exit_code, BB_EXIT_WARN);
                return;
            }
            res->zero_holes++;
            raise_exit(&res->exit_code, BB_EXIT_CORRUPT);
            off += BB_RECORD_SIZE;
            continue;
        }

        bb_record_t rec;
        if (!valid_record_slot(slot, &rec)) {
            if (is_last && !discard_noted) {
                note_discard(buf, len, off, res);
                discard_noted = true;
            }
            if (eff_mode == BB_RECOVER_CRASH_TOLERANT) {
                res->discarded_tail_bytes = len - off;
                res->discarded_records = (len - off) / BB_RECORD_SIZE;
                res->repair_offset = off;
                res->needs_repair = true;
                raise_exit(&res->exit_code, BB_EXIT_WARN);
                return;
            }
            res->crc_errors++;
            raise_exit(&res->exit_code, BB_EXIT_CORRUPT);
            off += BB_RECORD_SIZE;
            continue;
        }

        if (rec.event_type == BB_EVT_PAD) {
            res->pad_records++;
        } else {
            res->valid_records++;
            if (res->first_seq == 0ULL && rec.seq != 0ULL) {
                res->first_seq = rec.seq;
            }
            res->last_seq = rec.seq;
        }
        off += BB_RECORD_SIZE;
    }

    /* Handle 1..63 trailing bytes at EOF */
    if (tail_rem > 0u) {
        if (is_last && !discard_noted) {
            note_discard(buf, len, full_end, res);
        }
        if (eff_mode == BB_RECOVER_CRASH_TOLERANT) {
            res->discarded_tail_bytes = tail_rem;
            res->repair_offset = full_end;
            res->needs_repair = true;
            raise_exit(&res->exit_code, BB_EXIT_WARN);
        } else if (is_last) {
            if (is_all_zero(buf + full_end, tail_rem)) {
                res->zero_tail_bytes = tail_rem;
            } else {
                res->truncated_bytes = tail_rem;
            }
            res->repair_offset = full_end;
            res->needs_repair = true;
            raise_exit(&res->exit_code, BB_EXIT_WARN);
        } else {
            res->crc_errors++;
            raise_exit(&res->exit_code, BB_EXIT_CORRUPT);
        }
    }
}

void bb_recover_scan(const uint8_t *buf,
                     size_t len,
                     bb_recover_mode_t mode,
                     bb_scan_result_t *result) {
    bb_recover_scan_ex(buf, len, mode, true, result);
}

/* ---------- Exact (epoch, seq) tracking for dup/gap/unique accounting ---------- */

typedef struct {
    uint64_t epoch;
    uint64_t seq;
    uint8_t  used;
} seq_slot_t;

typedef struct {
    seq_slot_t *slots;
    size_t cap;
    size_t count;
} seq_set_t;

static uint64_t mix64(uint64_t x) {
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return x;
}

static int seq_set_grow(seq_set_t *s, size_t new_cap) {
    seq_slot_t *ns = (seq_slot_t *)calloc(new_cap, sizeof(*ns));
    if (ns == NULL) {
        return -1;
    }
    size_t mask = new_cap - 1u;
    for (size_t i = 0; i < s->cap; i++) {
        if (!s->slots[i].used) {
            continue;
        }
        size_t pos = (size_t)(mix64(s->slots[i].epoch ^ mix64(s->slots[i].seq)) & mask);
        while (ns[pos].used) {
            pos = (pos + 1u) & mask;
        }
        ns[pos] = s->slots[i];
    }
    free(s->slots);
    s->slots = ns;
    s->cap = new_cap;
    return 0;
}

/* Returns 1 if newly inserted, 0 if duplicate, -1 on OOM. */
static int seq_set_insert(seq_set_t *s, uint64_t epoch, uint64_t seq) {
    if (s->cap == 0u) {
        if (seq_set_grow(s, 4096u) != 0) {
            return -1;
        }
    } else if ((s->count + 1u) * 10u >= s->cap * 7u) {
        if (seq_set_grow(s, s->cap * 2u) != 0) {
            return -1;
        }
    }
    size_t mask = s->cap - 1u;
    size_t pos = (size_t)(mix64(epoch ^ mix64(seq)) & mask);
    while (s->slots[pos].used) {
        if (s->slots[pos].epoch == epoch && s->slots[pos].seq == seq) {
            return 0;
        }
        pos = (pos + 1u) & mask;
    }
    s->slots[pos].epoch = epoch;
    s->slots[pos].seq = seq;
    s->slots[pos].used = 1u;
    s->count++;
    return 1;
}

static void seq_set_free(seq_set_t *s) {
    free(s->slots);
    s->slots = NULL;
    s->cap = 0u;
    s->count = 0u;
}

typedef struct {
    uint64_t epoch;
    uint64_t max_seq;
    bool     has_seq;
    seq_set_t seen;
} epoch_tracker_t;

typedef struct {
    epoch_tracker_t *items;
    size_t len;
    size_t cap;
} epoch_map_t;

static epoch_tracker_t *epoch_map_get(epoch_map_t *m, uint64_t epoch, bool *is_new) {
    for (size_t i = 0; i < m->len; i++) {
        if (m->items[i].epoch == epoch) {
            if (is_new != NULL) {
                *is_new = false;
            }
            return &m->items[i];
        }
    }
    if (m->len == m->cap) {
        size_t ncap = (m->cap == 0u) ? 8u : (m->cap * 2u);
        epoch_tracker_t *tmp = (epoch_tracker_t *)realloc(m->items, ncap * sizeof(*tmp));
        if (tmp == NULL) {
            return NULL;
        }
        m->items = tmp;
        m->cap = ncap;
    }
    epoch_tracker_t *e = &m->items[m->len++];
    memset(e, 0, sizeof(*e));
    e->epoch = epoch;
    if (is_new != NULL) {
        *is_new = true;
    }
    return e;
}

static void epoch_map_free(epoch_map_t *m) {
    for (size_t i = 0; i < m->len; i++) {
        seq_set_free(&m->items[i].seen);
    }
    free(m->items);
    m->items = NULL;
    m->len = 0u;
    m->cap = 0u;
}

static int read_entire_file(const char *path, uint8_t **out_buf, size_t *out_len) {
    *out_buf = NULL;
    *out_len = 0u;

    int fd = bb_io->open(path, O_RDONLY, 0);
    if (fd < 0) {
        return -1;
    }
    struct stat st;
    if (bb_io->fstat(fd, &st) != 0) {
        int saved = errno;
        bb_io->close(fd);
        errno = saved;
        return -1;
    }
    if (st.st_size < 0) {
        bb_io->close(fd);
        errno = EIO;
        return -1;
    }
    size_t len = (size_t)st.st_size;
    if (len == 0u) {
        bb_io->close(fd);
        return 0;
    }
    uint8_t *buf = (uint8_t *)malloc(len);
    if (buf == NULL) {
        bb_io->close(fd);
        errno = ENOMEM;
        return -1;
    }
    size_t done = 0u;
    while (done < len) {
        ssize_t n = bb_io->read(fd, buf + done, len - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int saved = errno;
            free(buf);
            bb_io->close(fd);
            errno = saved;
            return -1;
        }
        if (n == 0) {
            free(buf);
            bb_io->close(fd);
            errno = EIO;
            return -1;
        }
        done += (size_t)n;
    }
    bb_io->close(fd);
    *out_buf = buf;
    *out_len = done;
    return 0;
}

static int backup_and_truncate(const char *dir,
                               uint32_t seg_id,
                               const char *seg_path,
                               const uint8_t *buf,
                               size_t file_len,
                               size_t repair_offset,
                               bool copy_discarded,
                               char *disc_path,
                               size_t disc_cap) {
    if (repair_offset > file_len) {
        errno = EINVAL;
        return -1;
    }

    if (copy_discarded && file_len > repair_offset) {
        if (bb_format_discarded_path(disc_path, disc_cap, dir, seg_id) != 0) {
            errno = ENAMETOOLONG;
            return -1;
        }
        /* Reserve the name atomically. A failed earlier repair may have
         * left evidence at any suffix, including an incomplete copy. */
        const size_t base_len = strlen(disc_path);
        int dfd;
        for (uint32_t suffix = 0; ; ++suffix) {
            if (suffix) {
                size_t room = disc_cap - base_len;
                int n = snprintf(disc_path + base_len, room, ".%u", suffix);
                if (n < 0 || (size_t)n >= room) {
                    errno = ENAMETOOLONG;
                    return -1;
                }
            }
            dfd = bb_io->open(disc_path, O_CREAT | O_EXCL | O_WRONLY, 0644);
            if (dfd >= 0) break;
            if (errno != EEXIST || suffix == UINT32_MAX) return -1;
        }
        if (bb_write_all(dfd, buf + repair_offset, file_len - repair_offset) != 0 ||
            bb_fdatasync_retry(dfd) != 0) {
            int saved = errno;
            bb_io->close(dfd);
            errno = saved;
            return -1;
        }
        if (bb_io->close(dfd) != 0) {
            return -1;
        }
        if (bb_fsync_dir(dir) != 0) {
            return -1;
        }
    }

    int sfd = bb_io->open(seg_path, O_WRONLY, 0);
    if (sfd < 0) {
        return -1;
    }
    if (bb_io->ftruncate(sfd, (off_t)repair_offset) != 0 || bb_fdatasync_retry(sfd) != 0) {
        int saved = errno;
        bb_io->close(sfd);
        errno = saved;
        return -1;
    }
    if (bb_io->close(sfd) != 0) {
        return -1;
    }
    return bb_fsync_dir(dir);
}

int bb_recover_dir(const char *dir,
                   bb_recover_mode_t mode,
                   bool repair,
                   bb_recover_summary_t *summary,
                   bb_record_t *last_recs,
                   size_t dump_cap,
                   size_t *out_dump_count) {
    uint64_t t0 = mono_ns();
    memset(summary, 0, sizeof(*summary));
    summary->exit_code = BB_EXIT_CLEAN;
    if (out_dump_count != NULL) {
        *out_dump_count = 0u;
    }

    bb_seg_entry_t *entries = NULL;
    size_t nsegs = 0u;
    if (bb_list_segments(dir, &entries, &nsegs) != 0) {
        summary->exit_code = BB_EXIT_IO_ERR;
        return -1;
    }
    if (nsegs == 0u) {
        free(entries);
        summary->recovery_time_ms = (double)(mono_ns() - t0) / 1e6;
        return 0;
    }

    epoch_map_t epochs = { 0 };
    size_t dump_pos = 0u;
    size_t dump_total = 0u;

    for (size_t i = 0; i < nsegs; i++) {
        bool is_last = (i + 1u == nsegs);
        uint8_t *buf = NULL;
        size_t len = 0u;
        if (read_entire_file(entries[i].path, &buf, &len) != 0) {
            epoch_map_free(&epochs);
            free(entries);
            summary->exit_code = BB_EXIT_IO_ERR;
            return -1;
        }

        bb_scan_result_t sr;
        bb_recover_scan_ex(buf, len, mode, is_last, &sr);
        raise_exit(&summary->exit_code, sr.exit_code);
        summary->valid_records += sr.valid_records;
        summary->pad_records += sr.pad_records;
        summary->truncated_bytes += sr.truncated_bytes;
        summary->zero_tail_bytes += sr.zero_tail_bytes;
        summary->discarded_tail_bytes += sr.discarded_tail_bytes;
        summary->discarded_records += sr.discarded_records;
        summary->discarded_segments += sr.discarded_segments;
        summary->crc_errors += sr.crc_errors;
        summary->zero_holes += sr.zero_holes;
        summary->valid_after_discard += sr.valid_after_discard;
        if (is_last) {
            summary->first_bad_nonzero = sr.first_bad_nonzero;
            summary->repair_offset = sr.repair_offset;
        }

        if (sr.header_valid) {
            summary->last_seg_id = sr.segment_id;
            /* Empty and PAD-only segments have no sequence of their own.
             * Carry forward telemetry only within the same producer epoch. */
            if (summary->last_epoch != sr.ring_epoch) summary->last_seq = 0;
            summary->last_epoch = sr.ring_epoch;
            if (entries[i].segment_id != sr.segment_id) {
                /* Filename/header mismatch indicates corruption in segment identity */
                summary->crc_errors++;
                raise_exit(&summary->exit_code, BB_EXIT_CORRUPT);
            }

            bool is_new_epoch = false;
            epoch_tracker_t *et = epoch_map_get(&epochs, sr.ring_epoch, &is_new_epoch);
            if (et == NULL) {
                free(buf);
                epoch_map_free(&epochs);
                free(entries);
                errno = ENOMEM;
                summary->exit_code = BB_EXIT_IO_ERR;
                return -1;
            }
            if (is_new_epoch) {
                summary->epochs++;
            }

            /* Scan valid telemetry records for sequence accounting & optional --dump-last */
            size_t scan_end = sr.needs_repair && mode == BB_RECOVER_CRASH_TOLERANT && is_last
                              ? sr.repair_offset
                              : (sizeof(bb_seg_header_t) +
                                 ((len >= sizeof(bb_seg_header_t))
                                  ? ((len - sizeof(bb_seg_header_t)) / BB_RECORD_SIZE) * BB_RECORD_SIZE
                                  : 0u));
            for (size_t off = sizeof(bb_seg_header_t); off + BB_RECORD_SIZE <= scan_end; off += BB_RECORD_SIZE) {
                const uint8_t *slot = buf + off;
                if (is_all_zero(slot, BB_RECORD_SIZE)) {
                    if (is_last && is_all_zero(slot, len - off)) {
                        break;
                    }
                    continue;
                }
                bb_record_t rec;
                if (!valid_record_slot(slot, &rec)) {
                    continue;
                }
                if (rec.event_type == BB_EVT_PAD) {
                    continue;
                }
                if (summary->first_seq == 0ULL && rec.seq != 0ULL) {
                    summary->first_seq = rec.seq;
                }
                summary->last_seq = rec.seq;

                int ins = seq_set_insert(&et->seen, sr.ring_epoch, rec.seq);
                if (ins < 0) {
                    free(buf);
                    epoch_map_free(&epochs);
                    free(entries);
                    errno = ENOMEM;
                    summary->exit_code = BB_EXIT_IO_ERR;
                    return -1;
                }
                if (ins == 0) {
                    summary->dup_seqs++;
                    raise_exit(&summary->exit_code, BB_EXIT_WARN);
                } else {
                    summary->unique_telemetry_records++;
                    /* A new epoch starts at 1. A retained suffix instead carries
                     * the prior segment's last sequence in its first header. */
                    uint64_t prior = et->has_seq ? et->max_seq : sr.prev_last_seq;
                    if (rec.seq > prior && rec.seq - prior > 1ULL) {
                        summary->seq_gaps++;
                        summary->missing_events += rec.seq - prior - 1ULL;
                        raise_exit(&summary->exit_code, BB_EXIT_WARN);
                    }
                    if (!et->has_seq || rec.seq > et->max_seq) {
                        et->max_seq = rec.seq;
                        et->has_seq = true;
                    }
                }

                if (last_recs != NULL && dump_cap > 0u) {
                    last_recs[dump_pos] = rec;
                    dump_pos = (dump_pos + 1u) % dump_cap;
                    dump_total++;
                }
            }
        } else {
            /* Track highest segment id from filename even if last segment was 0B/partial header */
            if (entries[i].segment_id > summary->last_seg_id) {
                summary->last_seg_id = entries[i].segment_id;
            }
        }

        /* The sorted scan has checked every sealed segment and the final
         * header identity before this sole mutation point. Fail closed. */
        if (repair && is_last && sr.needs_repair && summary->exit_code != BB_EXIT_CORRUPT) {
            bool copy_disc = (mode == BB_RECOVER_CRASH_TOLERANT);
            if (backup_and_truncate(dir,
                                    entries[i].segment_id,
                                    entries[i].path,
                                    buf,
                                    len,
                                    sr.repair_offset,
                                    copy_disc,
                                    summary->discarded_path,
                                    sizeof(summary->discarded_path)) != 0) {
                free(buf);
                epoch_map_free(&epochs);
                free(entries);
                summary->exit_code = BB_EXIT_IO_ERR;
                return -1;
            }
        }

        free(buf);
    }

    /* Unwrap ring buffer for --dump-last N in chronological order */
    if (last_recs != NULL && dump_cap > 0u && out_dump_count != NULL) {
        size_t n = (dump_total < dump_cap) ? dump_total : dump_cap;
        if (dump_total > dump_cap) {
            bb_record_t *tmp = (bb_record_t *)malloc(dump_cap * sizeof(*tmp));
            if (tmp != NULL) {
                for (size_t k = 0; k < dump_cap; k++) {
                    tmp[k] = last_recs[(dump_pos + k) % dump_cap];
                }
                memcpy(last_recs, tmp, dump_cap * sizeof(*tmp));
                free(tmp);
            }
        }
        *out_dump_count = n;
    }

    epoch_map_free(&epochs);
    free(entries);
    summary->recovery_time_ms = (double)(mono_ns() - t0) / 1e6;
    return 0;
}
