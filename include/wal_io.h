#ifndef BB_WAL_IO_H
#define BB_WAL_IO_H

#include <sys/types.h>
#include <sys/stat.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "bb_config.h"
#include "latency_hist.h"
#include "wal_format.h"

/* Robust POSIX helpers handling EINTR and short writes. */
int bb_write_all(int fd, const void *buf, size_t len);
int bb_fdatasync_retry(int fd);
int bb_fsync_retry(int fd);
int bb_fsync_dir(const char *dir_path);
int bb_read_boot_id(uint8_t out[16]);

/* Seal an existing surviving segment on disk (fdatasync + fsync dir) before creating seg_id+1. */
int bb_seal_existing_last_segment(const char *dir, uint32_t seg_id);

/* Safely open a NEW oracle sidecar file without ever truncating existing files,
 * WAL segments, discarded evidence, symlinks, or hard links.
 * Rejects any pre-existing path, symlink, or WAL/discarded-shaped basename. */
int bb_open_oracle_exclusive(const char *oracle_path, int *out_fd);

/* Safely close an exclusively created oracle fd without unlinking by pathname.
 * POSIX provides no unlink-by-fd primitive; retaining an empty oracle file on failure
 * guarantees cleanup can never delete a concurrently replaced or unrelated file. */
int bb_cleanup_oracle_exclusive(int *fd_io, const char *oracle_path, const struct stat *created_st);

/* Segment filename helpers ("bb_seg_000001.wal"). */
int bb_format_seg_path(char *out, size_t out_sz, const char *dir, uint32_t seg_id);
int bb_format_discarded_path(char *out, size_t out_sz, const char *dir, uint32_t seg_id);
bool bb_parse_seg_filename(const char *name, uint32_t *out_seg_id);

/* Build a valid 64-byte segment header (computes header_crc32c). */
void bb_make_seg_header(bb_seg_header_t *hdr,
                        uint32_t segment_id,
                        uint64_t ring_epoch,
                        uint64_t prev_last_seq,
                        const uint8_t boot_id[16]);

/* Build a valid 64-byte BB_EVT_PAD record (type 5, seq 0, zero payload, valid CRC-32C). */
void bb_make_pad_record(bb_record_t *rec, uint64_t ts_mono_ns);

/* Optional segment metadata for directory listing. */
typedef struct {
    uint32_t segment_id;
    char path[512];
} bb_seg_entry_t;

/* Per-thread backend. Tests install a private in-memory filesystem before
 * opening a WAL. All handles must be closed before changing backends. */
typedef struct bb_io_ops {
    int (*open)(const char *, int, mode_t);
    ssize_t (*write)(int, const void *, size_t);
    ssize_t (*pwrite)(int, const void *, size_t, off_t);
    ssize_t (*read)(int, void *, size_t);
    int (*fstat)(int, struct stat *);
    int (*fdatasync)(int);
    int (*fsync)(int);
    int (*ftruncate)(int, off_t);
    int (*close)(int);
    int (*unlink)(const char *);
    int (*mkdir)(const char *, mode_t);
    int (*list)(const char *, bb_seg_entry_t **, size_t *);
} bb_io_ops;

extern const bb_io_ops bb_posix_io;
extern _Thread_local const bb_io_ops *bb_io;

/* List all bb_seg_*.wal files in dir, sorted ascending by segment_id.
 * Caller must free(*out_entries). Returns 0 on success, -1 on error (errno set). */
int bb_list_segments(const char *dir, bb_seg_entry_t **out_entries, size_t *out_count);

/* Append-only segment writer (never rewrites any block in place). */
typedef struct {
    char dir[256];
    int dir_fd;
    int seg_fd;
    uint32_t seg_id;
    uint64_t ring_epoch;
    uint64_t prev_last_seq;
    uint64_t last_seq;           /* last non-PAD seq written (or staged in odirect) in current seg */
    uint64_t records_in_seg;     /* non-PAD + PAD records written/staged in current segment */
    uint64_t max_seg_bytes;      /* --seg-bytes (multiple of 4096) */
    uint64_t max_seg_records;    /* max_seg_bytes / 64 - 1 */
    uint32_t max_segments;       /* 0 = unlimited */
    bb_durability_mode_t mode;
    uint32_t sync_ms;
    uint64_t last_sync_mono_ns;
    uint8_t  boot_id[16];

    /* Aligned 4096 B block buffer for O_DIRECT append-only writes.
     * Allocated with posix_memalign(..., max(4096, pagesize), 4096). */
    uint8_t *blk_buf;
    size_t   blk_align;
    size_t   blk_used;           /* bytes currently staged in blk_buf (0..4096) */
    uint64_t blk_file_offset;    /* file offset where blk_buf will be written once */
    bool     header_staged;      /* true before block 0 has been written to disk */
    bool     seg_open;
    bool     retention_pending; /* until the first synced telemetry in this segment */

    /* Exact staged/unsynced telemetry timestamp queues (excluding PAD) so:
     *   1) O_DIRECT SHM tail never advances for records still staged in userspace.
     *   2) Every telemetry record is recorded in write_ret_hist and commit_hist
     *      EXACTLY once across batch syncs, periodic flushes, rotations, epoch switches,
     *      and final shutdown. */
    uint64_t *staged_ts;         /* real records currently staged in blk_buf (odirect) */
    size_t    staged_count;
    size_t    staged_cap;
    uint64_t *unsynced_ts;       /* real records written, awaiting fdatasync */
    size_t    unsynced_count;
    size_t    unsynced_cap;

    /* Accounting & latency stats */
    uint64_t committed_records;  /* non-PAD records written (and synced in sync/odirect modes) */
    uint64_t synced_records;     /* covered by successful file syncs */
    uint64_t written_records;    /* non-PAD records passed to write() successfully */
    uint64_t pad_records;        /* BB_EVT_PAD records emitted (odirect only) */
    uint64_t bytes_written;      /* total bytes passed to write() */
    uint64_t last_written_seq;   /* highest non-PAD seq passed to write() */
    uint64_t last_synced_seq;    /* highest non-PAD seq covered by completed sync */
    uint64_t pending_sync_seq;   /* highest non-PAD seq awaiting fdatasync */
    bool     has_unsynced_data;

    /* Separate histograms: steady-state vs once-per-segment seal fdatasync spike */
    bb_latency_hist_t write_ret_hist;
    bb_latency_hist_t commit_hist;
    bb_latency_hist_t seal_hist;

    /* Optional sidecar oracle fd (separate filesystem) */
    int oracle_fd;
} bb_wal_writer_t;

typedef struct {
    const char *dir;
    uint64_t max_seg_bytes;
    uint32_t max_segments;
    bb_durability_mode_t mode;
    uint32_t sync_ms;
    uint32_t start_seg_id;
    uint64_t ring_epoch;
    uint64_t prev_last_seq;
    const char *oracle_path;     /* NULL to disable (used only when !has_oracle_fd) */
    bool has_oracle_fd;          /* true when caller transfers an already-opened exclusive fd */
    int  oracle_fd;              /* valid when has_oracle_fd; owned by writer on init success */
} bb_wal_writer_cfg_t;

int bb_wal_writer_init(bb_wal_writer_t *w, const bb_wal_writer_cfg_t *cfg);
void bb_wal_writer_destroy(bb_wal_writer_t *w);

/* Append a batch of telemetry records (length count).
 * - In buffered modes (none, fdatasync-batch, fsync-every): *out_ack_count counts records
 *   successfully written (and synced in fsync-every).
 * - In odirect mode: *out_ack_count counts ONLY real records flushed via write() AND
 *   confirmed via fdatasync(). Records still staged in userspace blk_buf are NOT counted;
 *   caller can inspect w->staged_count to peek subsequent records without advancing SHM tail.
 * Returns 0 on success, -1 on error (errno set; *out_ack_count still reflects any prefix
 * already durably acknowledged before the failure). */
int bb_wal_writer_append_batch(bb_wal_writer_t *w,
                               const bb_record_t *recs,
                               size_t count,
                               size_t *out_ack_count,
                               bool *out_synced);

/* Flush any staged odirect block (with PAD) and run fdatasync if dirty.
 * Records commit_hist for every pending unsynced telemetry record.
 * If out_ack_count != NULL, sets *out_ack_count to newly flushed+synced real records (odirect).
 * Returns 0 on success, -1 on error (errno set). */
int bb_wal_writer_sync_if_needed(bb_wal_writer_t *w, bool force_sync, size_t *out_ack_count);

/* Seal current segment (flush partial odirect block with PAD, ALWAYS fdatasync even in none mode)
 * and close it. If out_ack_count != NULL, sets *out_ack_count to newly flushed+synced real records.
 * Returns 0 on success, -1 on error (errno set). */
int bb_wal_writer_seal_current(bb_wal_writer_t *w, size_t *out_ack_count);

/* Switch to a new ring_epoch: seals current segment (even in none mode), opens segment_id+1
 * with prev_last_seq = 0, and fsyncs dir_fd. Returns 0 on success, -1 on error. */
int bb_wal_writer_switch_epoch(bb_wal_writer_t *w, uint64_t new_epoch, size_t *out_ack_count);

/* Open the next segment immediately (used on startup after recovery or rotation). */
int bb_wal_writer_open_next_seg(bb_wal_writer_t *w, uint64_t ring_epoch, uint64_t prev_last_seq);

#endif /* BB_WAL_IO_H */
