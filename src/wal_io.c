#include "wal_io.h"
#include "crc32c.h"
#include "recover_core.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static uint64_t mono_ns_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0ULL;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static uint64_t real_ns_now(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        return 0ULL;
    }
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

int bb_write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t done = 0u;
    while (done < len) {
        ssize_t n = bb_io->write(fd, p + done, len - done);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        if (n == 0) {
            errno = EIO;
            return -1;
        }
        done += (size_t)n;
    }
    return 0;
}

int bb_fdatasync_retry(int fd) {
    for (;;) {
        if (bb_io->fdatasync(fd) == 0) {
            return 0;
        }
        if (errno == EINTR) {
            continue;
        }
        return -1;
    }
}

int bb_fsync_retry(int fd) {
    for (;;) {
        if (bb_io->fsync(fd) == 0) {
            return 0;
        }
        if (errno == EINTR) {
            continue;
        }
        return -1;
    }
}

int bb_fsync_dir(const char *dir_path) {
    int dfd = bb_io->open(dir_path, O_RDONLY | O_DIRECTORY, 0);
    if (dfd < 0) {
        return -1;
    }
    int rc = bb_fsync_retry(dfd);
    int saved = errno;
    bb_io->close(dfd);
    errno = saved;
    return rc;
}

int bb_seal_existing_last_segment(const char *dir, uint32_t seg_id) {
    char path[512];
    if (bb_format_seg_path(path, sizeof(path), dir, seg_id) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }
    int fd = bb_io->open(path, O_RDWR, 0);
    if (fd < 0) {
        return -1;
    }
    if (bb_fdatasync_retry(fd) != 0) {
        int saved = errno;
        bb_io->close(fd);
        errno = saved;
        return -1;
    }
    if (bb_io->close(fd) != 0) {
        return -1;
    }
    return bb_fsync_dir(dir);
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return 10 + (c - 'a');
    }
    if (c >= 'A' && c <= 'F') {
        return 10 + (c - 'A');
    }
    return -1;
}

int bb_read_boot_id(uint8_t out[16]) {
    memset(out, 0, 16u);
    int fd = open("/proc/sys/kernel/random/boot_id", O_RDONLY);
    if (fd < 0) {
        return -1;
    }
    char buf[64];
    ssize_t n = read(fd, buf, sizeof(buf) - 1u);
    close(fd);
    if (n <= 0) {
        return -1;
    }
    buf[n] = '\0';

    size_t out_idx = 0u;
    int hi = -1;
    for (ssize_t i = 0; i < n && out_idx < 16u; i++) {
        if (buf[i] == '-') {
            continue;
        }
        int v = hex_val(buf[i]);
        if (v < 0) {
            break;
        }
        if (hi < 0) {
            hi = v;
        } else {
            out[out_idx++] = (uint8_t)((hi << 4) | v);
            hi = -1;
        }
    }
    return (out_idx == 16u) ? 0 : -1;
}


int bb_format_seg_path(char *out, size_t out_sz, const char *dir, uint32_t seg_id) {
    int n = snprintf(out, out_sz, "%s/bb_seg_%06u.wal", dir, seg_id);
    return (n > 0 && (size_t)n < out_sz) ? 0 : -1;
}

int bb_format_discarded_path(char *out, size_t out_sz, const char *dir, uint32_t seg_id) {
    int n = snprintf(out, out_sz, "%s/bb_seg_%06u.wal.discarded", dir, seg_id);
    return (n > 0 && (size_t)n < out_sz) ? 0 : -1;
}

bool bb_parse_seg_filename(const char *name, uint32_t *out_seg_id) {
    const char *prefix = "bb_seg_";
    const char *suffix = ".wal";
    size_t plen = 7u;
    size_t slen = 4u;
    size_t nlen = strlen(name);
    if (nlen <= plen + slen) {
        return false;
    }
    if (strncmp(name, prefix, plen) != 0) {
        return false;
    }
    if (strcmp(name + nlen - slen, suffix) != 0) {
        return false;
    }
    uint64_t id = 0ULL;
    for (size_t i = plen; i < nlen - slen; i++) {
        if (name[i] < '0' || name[i] > '9') {
            return false;
        }
        id = id * 10ULL + (uint64_t)(name[i] - '0');
        if (id > UINT32_MAX) {
            return false;
        }
    }
    if (id == 0ULL) {
        return false;
    }
    if (out_seg_id != NULL) {
        *out_seg_id = (uint32_t)id;
    }
    return true;
}

static int cmp_seg_entry(const void *a, const void *b) {
    const bb_seg_entry_t *ea = (const bb_seg_entry_t *)a;
    const bb_seg_entry_t *eb = (const bb_seg_entry_t *)b;
    if (ea->segment_id < eb->segment_id) {
        return -1;
    }
    if (ea->segment_id > eb->segment_id) {
        return 1;
    }
    return 0;
}

static int posix_open(const char *path, int flags, mode_t mode) {
    return open(path, flags, mode);
}

static int posix_list(const char *dir, bb_seg_entry_t **out_entries, size_t *out_count);
const bb_io_ops bb_posix_io = {
    .open = posix_open, .write = write, .pwrite = pwrite, .read = read,
    .fstat = fstat, .fdatasync = fdatasync, .fsync = fsync,
    .ftruncate = ftruncate, .close = close, .unlink = unlink,
    .mkdir = mkdir, .list = posix_list
};
_Thread_local const bb_io_ops *bb_io = &bb_posix_io;

int bb_list_segments(const char *dir, bb_seg_entry_t **out_entries, size_t *out_count) {
    return bb_io->list(dir, out_entries, out_count);
}

static int posix_list(const char *dir, bb_seg_entry_t **out_entries, size_t *out_count) {
    *out_entries = NULL;
    *out_count = 0u;

    DIR *d = opendir(dir);
    if (d == NULL) {
        return -1;
    }

    bb_seg_entry_t *arr = NULL;
    size_t cap = 0u;
    size_t len = 0u;
    struct dirent *ent;
    for (;;) {
        errno = 0;
        ent = readdir(d);
        if (!ent) {
            int error = errno;
            if (!error) break;
            free(arr);
            closedir(d);
            errno = error;
            return -1;
        }
        uint32_t seg_id = 0u;
        if (!bb_parse_seg_filename(ent->d_name, &seg_id)) {
            continue;
        }
        if (len == cap) {
            size_t new_cap = (cap == 0u) ? 16u : (cap * 2u);
            bb_seg_entry_t *tmp = (bb_seg_entry_t *)realloc(arr, new_cap * sizeof(*arr));
            if (tmp == NULL) {
                int saved = errno;
                free(arr);
                closedir(d);
                errno = saved;
                return -1;
            }
            arr = tmp;
            cap = new_cap;
        }
        arr[len].segment_id = seg_id;
        int n = snprintf(arr[len].path, sizeof(arr[len].path), "%s/%s", dir, ent->d_name);
        if (n <= 0 || (size_t)n >= sizeof(arr[len].path)) {
            free(arr);
            closedir(d);
            errno = ENAMETOOLONG;
            return -1;
        }
        len++;
    }
    closedir(d);

    if (len > 1u) {
        qsort(arr, len, sizeof(*arr), cmp_seg_entry);
    }
    *out_entries = arr;
    *out_count = len;
    return 0;
}

void bb_make_seg_header(bb_seg_header_t *hdr,
                        uint32_t segment_id,
                        uint64_t ring_epoch,
                        uint64_t prev_last_seq,
                        const uint8_t boot_id[16]) {
    memset(hdr, 0, sizeof(*hdr));
    memcpy(hdr->magic, BB_SEG_MAGIC, BB_SEG_MAGIC_LEN);
    hdr->version = BB_FORMAT_VER;
    hdr->segment_id = segment_id;
    hdr->ring_epoch = ring_epoch;
    hdr->prev_last_seq = prev_last_seq;
    hdr->created_real_ns = real_ns_now();
    if (boot_id != NULL) {
        memcpy(hdr->boot_id, boot_id, 16u);
    }
    hdr->reserved = 0u;
    hdr->header_crc32c = bb_crc32c(hdr, 60u);
}

void bb_make_pad_record(bb_record_t *rec, uint64_t ts_mono_ns) {
    memset(rec, 0, sizeof(*rec));
    rec->magic = BB_REC_MAGIC;
    rec->event_type = BB_EVT_PAD;
    rec->flags = 0u;
    rec->seq = 0ULL;
    rec->ts_mono_ns = ts_mono_ns;
    rec->crc32c = bb_crc32c(rec, 60u);
}

static int append_oracle(bb_wal_writer_t *w, uint64_t seq) {
    if (w->oracle_fd < 0 || seq == 0ULL) {
        return 0;
    }
    char line[64];
    int n = snprintf(line, sizeof(line), "synced_seq=%llu\n", (unsigned long long)seq);
    if (n <= 0 || (size_t)n >= sizeof(line)) {
        return -1;
    }
    return bb_write_all(w->oracle_fd, line, (size_t)n);
}

static int push_ts_vec(uint64_t **vec, size_t *count, size_t *cap, uint64_t ts) {
    if (*count == *cap) {
        size_t ncap = (*cap == 0u) ? 256u : (*cap * 2u);
        uint64_t *tmp = (uint64_t *)realloc(*vec, ncap * sizeof(*tmp));
        if (tmp == NULL) {
            errno = ENOMEM;
            return -1;
        }
        *vec = tmp;
        *cap = ncap;
    }
    (*vec)[(*count)++] = ts;
    return 0;
}

static void record_ts_vec(bb_latency_hist_t *h, const uint64_t *ts, size_t count, uint64_t done_ns) {
    for (size_t i = 0; i < count; i++) {
        uint64_t dt = (done_ns >= ts[i]) ? (done_ns - ts[i]) : 0ULL;
        bb_hist_record(h, dt);
    }
}

static int enforce_retention(bb_wal_writer_t *w);

static int account_file_sync(bb_wal_writer_t *w, uint64_t sync_done_ns) {
    w->synced_records = w->written_records;
    if (w->mode != BB_DUR_NONE) w->committed_records = w->synced_records;
    if (w->unsynced_count > 0u) {
        record_ts_vec(&w->commit_hist, w->unsynced_ts, w->unsynced_count, sync_done_ns);
        w->unsynced_count = 0u;
    }

    /* The directory entry was synced at creation. A header or PAD alone
     * is never a replacement for existing telemetry. */
    if (w->retention_pending && w->pending_sync_seq != 0) {
        if (enforce_retention(w) != 0) return -1;
        w->retention_pending = false;
    }
    return 0;
}

/* A failed earlier append can leave a valid header or one PAD-only
 * block. These are the only empty forms emitted by the writer. Use the
 * strict scanner before treating a small sealed segment as expendable. */
static int empty_segment(const bb_seg_entry_t *entry) {
    int fd = bb_io->open(entry->path, O_RDONLY, 0);
    if (fd < 0) return -1;
    struct stat st;
    uint8_t block[BB_SECTOR_ALIGN];
    if (bb_io->fstat(fd, &st) != 0) goto fail;
    if (st.st_size > (off_t)sizeof(block)) return bb_io->close(fd);
    if (st.st_size < (off_t)sizeof(bb_seg_header_t)) {
        errno = EIO;
        goto fail;
    }
    size_t len = (size_t)st.st_size;
    for (size_t off = 0; off < len;) {
        ssize_t n = bb_io->read(fd, block + off, len - off);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) {
            if (!n) errno = EIO;
            goto fail;
        }
        off += (size_t)n;
    }
    if (bb_io->close(fd) != 0) return -1;
    bb_scan_result_t scan;
    bb_recover_scan_ex(block, len, BB_RECOVER_STRICT, false, &scan);
    if (!scan.header_valid || scan.segment_id != entry->segment_id ||
        scan.exit_code == BB_EXIT_CORRUPT) {
        errno = EIO;
        return -1;
    }
    return scan.valid_records == 0;
fail: {
        int saved = errno;
        bb_io->close(fd);
        errno = saved;
        return -1;
    }
}

static int enforce_retention(bb_wal_writer_t *w) {
    bb_seg_entry_t *entries = NULL;
    size_t count = 0;
    if (bb_list_segments(w->dir, &entries, &count) != 0) return -1;
    if (count <= w->max_segments) {
        free(entries);
        return 0;
    }

    /* Select all victims before unlinking. Prefer empty files, then the
     * oldest telemetry. Never delete the current or a newer segment. */
    size_t excess = count - w->max_segments;
    int error = 0;
    for (size_t i = 0; i < count && excess; ++i) {
        if (entries[i].segment_id >= w->seg_id) break;
        int empty = empty_segment(&entries[i]);
        if (empty < 0) {
            error = errno;
            break;
        }
        if (empty) {
            entries[i].segment_id = 0; /* reserved marker for removal */
            --excess;
        }
    }
    bool changed = false;
    for (size_t i = 0; !error && i < count; ++i) {
        if (entries[i].segment_id >= w->seg_id) break;
        if (entries[i].segment_id != 0) {
            if (!excess) continue;
            --excess;
        }
        if (bb_io->unlink(entries[i].path) != 0) {
            error = errno;
            break;
        }
        changed = true;
    }
    free(entries);
    if (changed && bb_fsync_retry(w->dir_fd) != 0) return -1;
    if (error || excess) {
        errno = error ? error : EIO;
        return -1;
    }
    return 0;
}

/* Flush and sync the staged 4096 B O_DIRECT block ONCE (padding with PAD if partial).
 * Guarantees that staged real records are accounted in write_ret_hist, commit_hist,
 * committed_records, and *out_ack_count ONLY after BOTH write() and fdatasync() succeed. */
static int flush_and_sync_odirect_block(bb_wal_writer_t *w,
                                        bool pad_if_partial,
                                        bool *out_wrote_and_synced,
                                        size_t *out_ack_count) {
    if (out_wrote_and_synced != NULL) {
        *out_wrote_and_synced = false;
    }
    if (out_ack_count != NULL) {
        *out_ack_count = 0u;
    }
    if (w->blk_used == 0u) {
        return 0;
    }
    if (w->blk_used < BB_SECTOR_ALIGN) {
        if (!pad_if_partial) {
            return 0;
        }
        uint64_t ts = mono_ns_now();
        while (w->blk_used < BB_SECTOR_ALIGN) {
            bb_record_t pad;
            bb_make_pad_record(&pad, ts);
            memcpy(w->blk_buf + w->blk_used, &pad, sizeof(pad));
            w->blk_used += sizeof(pad);
            w->pad_records++;
            w->records_in_seg++;
        }
    }

    if (bb_write_all(w->seg_fd, w->blk_buf, BB_SECTOR_ALIGN) != 0) {
        return -1;
    }
    uint64_t wr_done = mono_ns_now();
    w->bytes_written += BB_SECTOR_ALIGN;
    w->blk_file_offset += BB_SECTOR_ALIGN;
    w->blk_used = 0u;
    w->header_staged = false;
    w->has_unsynced_data = true;

    size_t real_count = w->staged_count;
    if (real_count > 0u) {
        record_ts_vec(&w->write_ret_hist, w->staged_ts, real_count, wr_done);
        w->written_records += real_count;
        w->last_written_seq = w->last_seq;
        w->pending_sync_seq = w->last_seq;
        for (size_t i = 0; i < real_count; i++) {
            if (push_ts_vec(&w->unsynced_ts, &w->unsynced_count, &w->unsynced_cap, w->staged_ts[i]) != 0) {
                return -1;
            }
        }
        w->staged_count = 0u;
    }

    if (bb_fdatasync_retry(w->seg_fd) != 0) {
        return -1;
    }
    uint64_t sync_done = mono_ns_now();
    if (account_file_sync(w, sync_done) != 0) return -1;


    if (w->pending_sync_seq > 0ULL) {
        if (append_oracle(w, w->pending_sync_seq) != 0) {
            return -1;
        }
        w->last_synced_seq = w->pending_sync_seq;
        w->pending_sync_seq = 0ULL;
    }
    w->has_unsynced_data = false;
    w->last_sync_mono_ns = sync_done;

    if (out_wrote_and_synced != NULL) {
        *out_wrote_and_synced = true;
    }
    if (out_ack_count != NULL) {
        *out_ack_count = real_count;
    }
    return 0;
}

static bool is_wal_or_evidence_basename(const char *path) {
    const char *base = strrchr(path, '/');
    base = (base != NULL) ? (base + 1) : path;
    if (bb_parse_seg_filename(base, NULL)) {
        return true;
    }
    size_t len = strlen(base);
    if (len >= 4u && strcmp(base + len - 4u, ".wal") == 0) {
        return true;
    }
    if (strstr(base, ".wal.discarded") != NULL) {
        return true;
    }
    return false;
}

int bb_open_oracle_exclusive(const char *oracle_path, int *out_fd) {
    if (out_fd == NULL || oracle_path == NULL || oracle_path[0] == '\0') {
        errno = EINVAL;
        return -1;
    }
    *out_fd = -1;
    if (is_wal_or_evidence_basename(oracle_path)) {
        errno = EEXIST;
        return -1;
    }
    /* Reject any existing entry, symlink, or hard link atomically at open time. */
    struct stat lst;
    if (lstat(oracle_path, &lst) == 0) {
        errno = EEXIST;
        return -1;
    }
    if (errno != ENOENT) {
        return -1;
    }
    int flags = O_CREAT | O_EXCL | O_WRONLY;
#if defined(O_NOFOLLOW)
    flags |= O_NOFOLLOW;
#endif
    int fd = bb_io->open(oracle_path, flags, 0644);
    if (fd < 0) {
        return -1;
    }
    *out_fd = fd;
    return 0;
}

int bb_cleanup_oracle_exclusive(int *fd_io, const char *oracle_path, const struct stat *created_st) {
    (void)oracle_path;
    (void)created_st;
    /* Close descriptor only. POSIX has no unlink-by-fd primitive; avoiding lstat()+unlink()
     * eliminates the pathname replacement window so cleanup can never delete an unrelated file. */
    if (fd_io != NULL && *fd_io >= 0) {
        int rc = bb_io->close(*fd_io);
        *fd_io = -1;
        return rc;
    }
    return 0;
}

int bb_wal_writer_init(bb_wal_writer_t *w, const bb_wal_writer_cfg_t *cfg) {
    if (w == NULL || cfg == NULL || cfg->dir == NULL) {
        errno = EINVAL;
        return -1;
    }
    if (cfg->max_seg_bytes < BB_SECTOR_ALIGN || (cfg->max_seg_bytes % BB_SECTOR_ALIGN) != 0u) {
        errno = EINVAL;
        return -1;
    }
    if (strlen(cfg->dir) >= sizeof(w->dir)) {
        errno = ENAMETOOLONG;
        return -1;
    }

    bb_crc32c_init();
    memset(w, 0, sizeof(*w));
    strncpy(w->dir, cfg->dir, sizeof(w->dir) - 1u);
    w->dir_fd = -1;
    w->seg_fd = -1;
    w->oracle_fd = -1;
    w->seg_id = (cfg->start_seg_id > 0u) ? (cfg->start_seg_id - 1u) : 0u;
    w->ring_epoch = cfg->ring_epoch;
    w->prev_last_seq = cfg->prev_last_seq;
    w->max_seg_bytes = cfg->max_seg_bytes;
    w->max_seg_records = (cfg->max_seg_bytes / BB_RECORD_SIZE) - 1u;
    w->max_segments = cfg->max_segments;
    w->mode = cfg->mode;
    w->sync_ms = (cfg->sync_ms > 0u) ? cfg->sync_ms : BB_DEFAULT_SYNC_MS;

    bb_hist_init(&w->write_ret_hist);
    bb_hist_init(&w->commit_hist);
    bb_hist_init(&w->seal_hist);
    (void)bb_read_boot_id(w->boot_id);

    if (bb_io->mkdir(w->dir, 0755) != 0 && errno != EEXIST) {
        return -1;
    }
    w->dir_fd = bb_io->open(w->dir, O_RDONLY | O_DIRECTORY, 0);
    if (w->dir_fd < 0) {
        return -1;
    }

    /* Align O_DIRECT user buffer to max(4096, OS page size) — Pi 5 uses 16 KiB pages. */
    long pgsz = sysconf(_SC_PAGESIZE);
    size_t align = (pgsz > (long)BB_SECTOR_ALIGN) ? (size_t)pgsz : (size_t)BB_SECTOR_ALIGN;
    void *buf = NULL;
    int rc = posix_memalign(&buf, align, BB_SECTOR_ALIGN);
    if (rc != 0 || buf == NULL) {
        bb_io->close(w->dir_fd);
        w->dir_fd = -1;
        errno = rc ? rc : ENOMEM;
        return -1;
    }
    memset(buf, 0, BB_SECTOR_ALIGN);
    w->blk_buf = (uint8_t *)buf;
    w->blk_align = align;

    if (cfg->has_oracle_fd && cfg->oracle_fd >= 0) {
        /* Transfer caller's already-opened exclusive descriptor (zero TOCTOU). */
        w->oracle_fd = cfg->oracle_fd;
    } else if (cfg->oracle_path != NULL && cfg->oracle_path[0] != '\0') {
        if (bb_open_oracle_exclusive(cfg->oracle_path, &w->oracle_fd) != 0) {
            int saved = errno;
            free(w->blk_buf);
            w->blk_buf = NULL;
            bb_io->close(w->dir_fd);
            w->dir_fd = -1;
            errno = saved;
            return -1;
        }
    }

    w->last_sync_mono_ns = mono_ns_now();
    return 0;
}

void bb_wal_writer_destroy(bb_wal_writer_t *w) {
    if (w == NULL) {
        return;
    }
    if (w->seg_fd >= 0) {
        bb_io->close(w->seg_fd);
        w->seg_fd = -1;
    }
    if (w->dir_fd >= 0) {
        bb_io->close(w->dir_fd);
        w->dir_fd = -1;
    }
    if (w->oracle_fd >= 0) {
        bb_io->close(w->oracle_fd);
        w->oracle_fd = -1;
    }
    free(w->blk_buf);
    w->blk_buf = NULL;
    free(w->staged_ts);
    w->staged_ts = NULL;
    w->staged_count = 0u;
    w->staged_cap = 0u;
    free(w->unsynced_ts);
    w->unsynced_ts = NULL;
    w->unsynced_count = 0u;
    w->unsynced_cap = 0u;
    w->seg_open = false;
}

int bb_wal_writer_open_next_seg(bb_wal_writer_t *w, uint64_t ring_epoch, uint64_t prev_last_seq) {
    if (w->seg_open) {
        if (bb_wal_writer_seal_current(w, NULL) != 0) {
            return -1;
        }
    }

    uint32_t next_id = w->seg_id + 1u;
    if (next_id == 0u) {
        errno = EOVERFLOW;
        return -1;
    }

    char path[512];
    if (bb_format_seg_path(path, sizeof(path), w->dir, next_id) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }

    int flags = O_CREAT | O_EXCL | O_WRONLY;
#if defined(O_DIRECT)
    if (w->mode == BB_DUR_ODIRECT) {
        flags |= O_DIRECT;
    }
#else
    if (w->mode == BB_DUR_ODIRECT) {
        errno = EINVAL;
        return -1;
    }
#endif

    int fd = bb_io->open(path, flags, 0644);
    if (fd < 0) {
        return -1;
    }

    /* Persist the new segment's directory entry immediately (seal-before-rotate contract). */
    if (bb_fsync_retry(w->dir_fd) != 0) {
        int saved = errno;
        bb_io->close(fd);
        errno = saved;
        return -1;
    }

    bb_seg_header_t hdr;
    bb_make_seg_header(&hdr, next_id, ring_epoch, prev_last_seq, w->boot_id);

    w->seg_fd = fd;
    w->seg_id = next_id;
    if (w->ring_epoch != ring_epoch) {
        w->last_synced_seq = 0;
        w->last_written_seq = 0;
    }
    w->ring_epoch = ring_epoch;
    w->prev_last_seq = prev_last_seq;
    w->last_seq = 0ULL;
    w->records_in_seg = 0ULL;
    w->blk_file_offset = 0ULL;
    w->has_unsynced_data = false;
    w->pending_sync_seq = 0ULL;
    w->staged_count = 0u;
    w->unsynced_count = 0u;
    w->seg_open = true;
    w->retention_pending = w->max_segments != 0u;

    if (w->mode == BB_DUR_ODIRECT) {
        /* Stage header in block 0; written ONCE with records (or PAD on seal). Never rewritten. */
        memset(w->blk_buf, 0, BB_SECTOR_ALIGN);
        memcpy(w->blk_buf, &hdr, sizeof(hdr));
        w->blk_used = sizeof(hdr);
        w->header_staged = true;
    } else {
        if (bb_write_all(w->seg_fd, &hdr, sizeof(hdr)) != 0) {
            int saved = errno;
            bb_io->close(w->seg_fd);
            w->seg_fd = -1;
            w->seg_open = false;
            errno = saved;
            return -1;
        }
        w->bytes_written += sizeof(hdr);
        w->blk_used = 0u;
        w->header_staged = false;
        w->has_unsynced_data = true;
    }

    w->last_sync_mono_ns = mono_ns_now();
    return 0;
}

int bb_wal_writer_seal_current(bb_wal_writer_t *w, size_t *out_ack_count) {
    if (out_ack_count != NULL) {
        *out_ack_count = 0u;
    }
    if (!w->seg_open) {
        return 0;
    }

    /* Flush any staged odirect block (with PAD records) so block 0 / tail block is written ONCE. */
    if (w->mode == BB_DUR_ODIRECT && w->blk_used > 0u) {
        size_t flushed = 0u;
        if (flush_and_sync_odirect_block(w, true, NULL, &flushed) != 0) {
            return -1;
        }
        if (out_ack_count != NULL) {
            *out_ack_count = flushed;
        }
    }

    /* ALWAYS run bb_io->fdatasync(seg_N_fd) before closing/rotating — even in none mode!
     * Record separately in seal_hist so steady-state commit latency stays unpolluted. */
    uint64_t t0 = mono_ns_now();
    if (bb_fdatasync_retry(w->seg_fd) != 0) {
        return -1;
    }
    uint64_t t1 = mono_ns_now();
    bb_hist_record(&w->seal_hist, (t1 >= t0) ? (t1 - t0) : 0ULL);

    /* Ensure every pending unsynced telemetry record gets its commit latency sample. */
    if (account_file_sync(w, t1) != 0) return -1;

    if (w->pending_sync_seq > 0ULL) {
        if (w->mode != BB_DUR_NONE && append_oracle(w, w->pending_sync_seq) != 0) {
            return -1;
        }
        w->last_synced_seq = w->pending_sync_seq;
        w->pending_sync_seq = 0ULL;
    }
    w->has_unsynced_data = false;

    int close_rc = bb_io->close(w->seg_fd);
    int saved_errno = errno;
    w->seg_fd = -1;
    w->seg_open = false;
    if (close_rc != 0) {
        errno = saved_errno;
        return -1;
    }
    return 0;
}

int bb_wal_writer_switch_epoch(bb_wal_writer_t *w, uint64_t new_epoch, size_t *out_ack_count) {
    if (bb_wal_writer_seal_current(w, out_ack_count) != 0) {
        return -1;
    }
    return bb_wal_writer_open_next_seg(w, new_epoch, 0ULL);
}

int bb_wal_writer_sync_if_needed(bb_wal_writer_t *w, bool force_sync, size_t *out_ack_count) {
    if (out_ack_count != NULL) {
        *out_ack_count = 0u;
    }
    if (!w->seg_open) {
        return 0;
    }

    uint64_t now = mono_ns_now();
    bool time_due = (now >= w->last_sync_mono_ns) &&
                    ((now - w->last_sync_mono_ns) >= ((uint64_t)w->sync_ms * 1000000ULL));

    if (w->mode == BB_DUR_NONE) {
        return 0;
    }

    if (w->mode == BB_DUR_ODIRECT) {
        if (!force_sync && !time_due) {
            return 0;
        }
        if (w->blk_used > 0u && !(w->header_staged && w->blk_used == sizeof(bb_seg_header_t) && !force_sync)) {
            return flush_and_sync_odirect_block(w, true, NULL, out_ack_count);
        }
        if (w->has_unsynced_data) {
            if (bb_fdatasync_retry(w->seg_fd) != 0) {
                return -1;
            }
            uint64_t done = mono_ns_now();
            if (account_file_sync(w, done) != 0) return -1;
            if (w->pending_sync_seq > 0ULL) {
                if (append_oracle(w, w->pending_sync_seq) != 0) {
                    return -1;
                }
                w->last_synced_seq = w->pending_sync_seq;
                w->pending_sync_seq = 0ULL;
            }
            w->has_unsynced_data = false;
            w->last_sync_mono_ns = done;
        }
        return 0;
    }

    /* Buffered modes (fdatasync-batch / fsync-every) */
    if (!w->has_unsynced_data) {
        return 0;
    }
    if (!force_sync && w->mode == BB_DUR_FDATASYNC_BATCH && !time_due) {
        return 0;
    }
    if (bb_fdatasync_retry(w->seg_fd) != 0) {
        return -1;
    }
    uint64_t done = mono_ns_now();
    if (account_file_sync(w, done) != 0) return -1;
    if (w->pending_sync_seq > 0ULL) {
        if (append_oracle(w, w->pending_sync_seq) != 0) {
            return -1;
        }
        w->last_synced_seq = w->pending_sync_seq;
        w->pending_sync_seq = 0ULL;
    }
    w->has_unsynced_data = false;
    w->last_sync_mono_ns = done;
    return 0;
}

int bb_wal_writer_append_batch(bb_wal_writer_t *w,
                               const bb_record_t *recs,
                               size_t count,
                               size_t *out_ack_count,
                               bool *out_synced) {
    size_t total_ack = 0u;
    if (out_ack_count != NULL) {
        *out_ack_count = 0u;
    }
    if (out_synced != NULL) {
        *out_synced = false;
    }
    if (count == 0u) {
        return 0;
    }
    if (!w->seg_open) {
        if (bb_wal_writer_open_next_seg(w, w->ring_epoch, w->prev_last_seq) != 0) {
            return -1;
        }
    }

    size_t idx = 0u;
    while (idx < count) {
        /* Rotate before exceeding --seg-bytes */
        if (w->records_in_seg >= w->max_seg_records) {
            uint64_t carry_seq = w->last_seq;
            uint64_t cur_epoch = w->ring_epoch;
            size_t seal_ack = 0u;
            if (bb_wal_writer_seal_current(w, &seal_ack) != 0) {
                if (out_ack_count != NULL) *out_ack_count = total_ack;
                return -1;
            }
            total_ack += seal_ack;
            if (bb_wal_writer_open_next_seg(w, cur_epoch, carry_seq) != 0) {
                if (out_ack_count != NULL) *out_ack_count = total_ack;
                return -1;
            }
        }

        uint64_t avail = w->max_seg_records - w->records_in_seg;
        size_t chunk = count - idx;
        if ((uint64_t)chunk > avail) {
            chunk = (size_t)avail;
        }

        if (w->mode == BB_DUR_ODIRECT) {
            size_t wrote_in_chunk = 0u;
            while (wrote_in_chunk < chunk) {
                size_t space = (BB_SECTOR_ALIGN - w->blk_used) / BB_RECORD_SIZE;
                size_t take = chunk - wrote_in_chunk;
                if (take > space) {
                    take = space;
                }
                const bb_record_t *src = &recs[idx + wrote_in_chunk];
                memcpy(w->blk_buf + w->blk_used, src, take * BB_RECORD_SIZE);
                w->blk_used += take * BB_RECORD_SIZE;
                w->records_in_seg += take;
                w->last_seq = src[take - 1u].seq;
                for (size_t i = 0; i < take; i++) {
                    if (push_ts_vec(&w->staged_ts, &w->staged_count, &w->staged_cap, src[i].ts_mono_ns) != 0) {
                        if (out_ack_count != NULL) *out_ack_count = total_ack;
                        return -1;
                    }
                }
                wrote_in_chunk += take;

                if (w->blk_used == BB_SECTOR_ALIGN) {
                    bool did_sync = false;
                    size_t flushed = 0u;
                    if (flush_and_sync_odirect_block(w, false, &did_sync, &flushed) != 0) {
                        if (out_ack_count != NULL) *out_ack_count = total_ack;
                        return -1;
                    }
                    total_ack += flushed;
                    if (did_sync && out_synced != NULL) {
                        *out_synced = true;
                    }
                }
            }
            /* Periodic time-based flush for a partial odirect block */
            uint64_t now = mono_ns_now();
            if (w->blk_used > 0u &&
                (now - w->last_sync_mono_ns) >= ((uint64_t)w->sync_ms * 1000000ULL)) {
                bool did_sync = false;
                size_t flushed = 0u;
                if (flush_and_sync_odirect_block(w, true, &did_sync, &flushed) != 0) {
                    if (out_ack_count != NULL) *out_ack_count = total_ack;
                    return -1;
                }
                total_ack += flushed;
                if (did_sync && out_synced != NULL) {
                    *out_synced = true;
                }
            }
            idx += chunk;
            continue;
        }

        /* Buffered modes: none, fdatasync-batch, fsync-every */
        if (bb_write_all(w->seg_fd, &recs[idx], chunk * BB_RECORD_SIZE) != 0) {
            if (out_ack_count != NULL) *out_ack_count = total_ack;
            return -1;
        }
        uint64_t wr_done = mono_ns_now();
        for (size_t i = 0; i < chunk; i++) {
            uint64_t ts = recs[idx + i].ts_mono_ns;
            uint64_t dt = (wr_done >= ts) ? (wr_done - ts) : 0ULL;
            bb_hist_record(&w->write_ret_hist, dt);
        }

        w->bytes_written += chunk * BB_RECORD_SIZE;
        w->records_in_seg += chunk;
        w->written_records += chunk;
        w->last_seq = recs[idx + chunk - 1u].seq;
        w->last_written_seq = w->last_seq;
        w->pending_sync_seq = w->last_seq;
        w->has_unsynced_data = true;

        if (w->mode == BB_DUR_NONE) {
            for (size_t i = 0; i < chunk; i++) {
                uint64_t ts = recs[idx + i].ts_mono_ns;
                uint64_t dt = (wr_done >= ts) ? (wr_done - ts) : 0ULL;
                bb_hist_record(&w->commit_hist, dt);
            }
            w->committed_records += chunk;
            total_ack += chunk;
            if (append_oracle(w, w->last_seq) != 0) {
                if (out_ack_count != NULL) *out_ack_count = total_ack;
                return -1;
            }
            /* The none oracle records write-return. Only sealing advances durable progress. */
        } else {
            for (size_t i = 0; i < chunk; i++) {
                if (push_ts_vec(&w->unsynced_ts, &w->unsynced_count, &w->unsynced_cap, recs[idx + i].ts_mono_ns) != 0) {
                    if (out_ack_count != NULL) *out_ack_count = total_ack;
                    return -1;
                }
            }
            /* Buffered tail advancement follows write, durable counts follow sync. */
            total_ack += chunk;
            if (w->mode == BB_DUR_FSYNC_EVERY ||
                ((wr_done - w->last_sync_mono_ns) >= ((uint64_t)w->sync_ms * 1000000ULL))) {
                if (bb_fdatasync_retry(w->seg_fd) != 0) {
                    total_ack -= chunk;
                    if (out_ack_count != NULL) *out_ack_count = total_ack;
                    return -1;
                }
                uint64_t sync_done = mono_ns_now();
                if (account_file_sync(w, sync_done) != 0) {
                    if (out_ack_count != NULL) *out_ack_count = total_ack;
                    return -1;
                }
                if (append_oracle(w, w->pending_sync_seq) != 0) {
                    if (out_ack_count != NULL) *out_ack_count = total_ack;
                    return -1;
                }
                w->last_synced_seq = w->pending_sync_seq;
                w->pending_sync_seq = 0ULL;
                w->has_unsynced_data = false;
                w->last_sync_mono_ns = sync_done;
                if (out_synced != NULL) {
                    *out_synced = true;
                }
            }
        }

        idx += chunk;
    }

    if (out_ack_count != NULL) {
        *out_ack_count = total_ack;
    }
    return 0;
}
