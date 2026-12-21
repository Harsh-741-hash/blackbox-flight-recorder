#include "bb_parse.h"
#include "crc32c.h"
#include "recover_core.h"
#include "shm_ring.h"
#include "wal_io.h"

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <signal.h>

static volatile sig_atomic_t stopping;
static void request_stop(int signo) {
    (void)signo;
    stopping = 1;
}

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int pin_cpu(int core) {
#if defined(__linux__)
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(core, &set);
    return pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
#else
    (void)core;
    return 0;
#endif
}

static int parse_durability(const char *s, bb_durability_mode_t *out) {
    if (strcmp(s, "none") == 0) {
        *out = BB_DUR_NONE;
        return 0;
    }
    if (strcmp(s, "fdatasync-batch") == 0) {
        *out = BB_DUR_FDATASYNC_BATCH;
        return 0;
    }
    if (strcmp(s, "fsync-every") == 0) {
        *out = BB_DUR_FSYNC_EVERY;
        return 0;
    }
    if (strcmp(s, "odirect") == 0) {
        *out = BB_DUR_ODIRECT;
        return 0;
    }
    return -1;
}

static const char *durability_name(bb_durability_mode_t m) {
    switch (m) {
    case BB_DUR_NONE:            return "none";
    case BB_DUR_FDATASYNC_BATCH: return "fdatasync-batch";
    case BB_DUR_FSYNC_EVERY:     return "fsync-every";
    case BB_DUR_ODIRECT:         return "odirect";
    default:                     return "unknown";
    }
}

static void sleep_ms(uint32_t ms) {
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000u);
    ts.tv_nsec = (long)(ms % 1000u) * 1000000L;
    while (nanosleep(&ts, &ts) == -1 && errno == EINTR) {
    }
}

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s --dir <wal_dir> [--name /bb_ring] "
            "[--mode none|fdatasync-batch|fsync-every|odirect] "
            "[--sync-ms N] [--batch N] [--seg-bytes N] [--max-segments N] "
            "[--oracle PATH] [--cpu CORE] [--exit-on-idle MS] [--wait-ring MS] "
            "[--accept-completed] [--accept-discard] [--crc auto|sw|hw]\n",
            prog);
}

/* Remove a trailing 0-byte segment (e.g., empty or repaired-to-zero) before creating seg_id+1
 * so it can NEVER become a corrupt non-final segment. Any .wal.discarded evidence is preserved. */
static int remove_empty_last_segment_if_zero(const char *dir, uint32_t seg_id) {
    char path[512];
    if (bb_format_seg_path(path, sizeof(path), dir, seg_id) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }
    struct stat st;
    if (stat(path, &st) != 0) {
        if (errno == ENOENT) {
            return 0;
        }
        return -1;
    }
    if (st.st_size != 0) {
        return 0;
    }
    if (bb_io->unlink(path) != 0) {
        return -1;
    }
    if (bb_fsync_dir(dir) != 0) {
        return -1;
    }
    return 0;
}

static int install_handlers(void) {
    struct sigaction sa = { .sa_handler = request_stop };
    sigemptyset(&sa.sa_mask);
    return sigaction(SIGTERM, &sa, NULL) || sigaction(SIGINT, &sa, NULL);
}

int main(int argc, char **argv) {
    if (install_handlers()) {
        perror("sigaction");
        return 1;
    }
    const char *dir = NULL;
    const char *shm_name = BB_RING_DEFAULT_NAME;
    const char *oracle_path = NULL;
    bb_durability_mode_t mode = BB_DUR_FDATASYNC_BATCH;
    uint32_t sync_ms = BB_DEFAULT_SYNC_MS;
    size_t batch_size = BB_DEFAULT_BATCH_SIZE;
    uint64_t seg_bytes = BB_DEFAULT_SEG_BYTES;
    uint32_t max_segments = BB_DEFAULT_MAX_SEGS;
    uint32_t exit_on_idle_ms = 0u; /* 0 = stay alive while producer is healthy/idle */
    uint32_t wait_ring_ms = 5000u;
    bool accept_completed = false;
    bool accept_discard = false;
    int cpu_core = -1;
    bb_crc_mode_t crc_mode = BB_CRC_AUTO;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--dir") == 0 && i + 1 < argc) {
            dir = argv[++i];
        } else if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
            shm_name = argv[++i];
        } else if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            if (parse_durability(argv[++i], &mode) != 0) {
                fprintf(stderr, "bb_writer: invalid --mode\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--sync-ms") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &sync_ms, 1u, UINT32_MAX)) {
                fprintf(stderr, "bb_writer: invalid --sync-ms\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--batch") == 0 && i + 1 < argc) {
            if (!bb_parse_size(argv[++i], &batch_size, 1u, 1024u)) {
                fprintf(stderr, "bb_writer: invalid --batch\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--seg-bytes") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &seg_bytes, BB_SECTOR_ALIGN, UINT64_MAX)) {
                fprintf(stderr, "bb_writer: invalid --seg-bytes\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--max-segments") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &max_segments, 0u, UINT32_MAX)) {
                fprintf(stderr, "bb_writer: invalid --max-segments\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--oracle") == 0 && i + 1 < argc) {
            oracle_path = argv[++i];
        } else if (strcmp(argv[i], "--cpu") == 0 && i + 1 < argc) {
            if (!bb_parse_cpu(argv[++i], &cpu_core)) {
                fprintf(stderr, "bb_writer: invalid --cpu\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--exit-on-idle") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &exit_on_idle_ms, 0u, UINT32_MAX)) {
                fprintf(stderr, "bb_writer: invalid --exit-on-idle\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--wait-ring") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &wait_ring_ms, 0u, UINT32_MAX)) {
                fprintf(stderr, "bb_writer: invalid --wait-ring\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--accept-completed") == 0) {
            accept_completed = true;
        } else if (strcmp(argv[i], "--accept-discard") == 0) {
            accept_discard = true;
        } else if (strcmp(argv[i], "--crc") == 0 && i + 1 < argc) {
            const char *m = argv[++i];
            if (strcmp(m, "auto") == 0) {
                crc_mode = BB_CRC_AUTO;
            } else if (strcmp(m, "sw") == 0) {
                crc_mode = BB_CRC_SW;
            } else if (strcmp(m, "hw") == 0) {
                crc_mode = BB_CRC_HW;
            } else {
                print_usage(argv[0]);
                return 1;
            }
        } else {
            print_usage(argv[0]);
            return 1;
        }
    }

    if (dir == NULL || dir[0] == '\0' || batch_size == 0u || batch_size > 1024u) {
        print_usage(argv[0]);
        return 1;
    }
    if (seg_bytes < BB_SECTOR_ALIGN || (seg_bytes % BB_SECTOR_ALIGN) != 0u) {
        fprintf(stderr, "bb_writer: --seg-bytes must be a multiple of %u\n", BB_SECTOR_ALIGN);
        return 1;
    }

    /* Exclusively create oracle ONCE before touching WAL directory, repairing, or sealing,
     * and retain ownership of its descriptor through bb_wal_writer_init() (zero TOCTOU). */
    int oracle_fd = -1;
    struct stat oracle_st;
    bool oracle_has_stat = false;
    if (oracle_path != NULL && oracle_path[0] != '\0') {
        if (bb_open_oracle_exclusive(oracle_path, &oracle_fd) != 0) {
            fprintf(stderr, "bb_writer: refusing oracle path '%s': %s\n",
                    oracle_path, strerror(errno));
            return 1;
        }
        if (fstat(oracle_fd, &oracle_st) != 0) {
            fprintf(stderr, "bb_writer: fstat oracle '%s' failed: %s\n",
                    oracle_path, strerror(errno));
            bb_cleanup_oracle_exclusive(&oracle_fd, NULL, NULL);
            return 1;
        }
        oracle_has_stat = true;
    }

    bb_crc32c_init();
    if (bb_crc32c_set_mode(crc_mode) != 0) {
        fprintf(stderr, "bb_writer: requested CRC mode unavailable on this CPU\n");
        bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
        return 1;
    }
    if (cpu_core >= 0 && pin_cpu(cpu_core) != 0) {
        fprintf(stderr, "bb_writer: warning: failed to pin to CPU %d: %s\n",
                cpu_core, strerror(errno));
    }

    /* Startup contract:
     * 1. Scan in crash-tolerant mode without changing anything. Refuse if valid records
     *    follow a damaged nonzero slot, unless --accept-discard is set. Then repair.
     * 2. Refuse corruption. Remove only the original final 0-byte segment (empty or repaired-to-zero) + fsync(dir_fd) so it
     *    can NEVER become a corrupt non-final segment when seg_id+1 is created.
     *    Any bb_seg_<id>.wal.discarded evidence is preserved on disk.
     * 3. Verify the surviving directory passes STRICT (exit 0 or 2, never 3).
     * 4. ALWAYS fdatasync the surviving previous segment + fsync(dir_fd) before creating
     *    segment_id+1 (seal-before-rotate across writer restarts), refusing rotation on failure. */
    bb_seg_entry_t *existing = NULL;
    size_t n_existing = 0u;
    uint32_t start_seg_id = 1u;
    uint64_t prev_epoch = 0ULL;
    uint64_t prev_last_seq = 0ULL;

    if (bb_list_segments(dir, &existing, &n_existing) != 0 && errno != ENOENT) {
        perror("bb_writer: list segments");
        bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
        return 1;
    }
    if (n_existing > 0u) {
        uint32_t highest_seen_id = existing[n_existing - 1u].segment_id;
        free(existing);
        bb_recover_summary_t rep;
        if (bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, false, &rep, NULL, 0u, NULL) != 0) {
            fprintf(stderr, "bb_writer: startup scan failed: %s\n", strerror(errno));
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 1;
        }

        if (rep.exit_code == BB_EXIT_CORRUPT) {
            fprintf(stderr, "bb_writer: corruption detected; refusing startup repair\n");
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return BB_EXIT_CORRUPT;
        }
        /* A torn append has nothing valid after it. Good records after a damaged
         * one mean the media changed, so let the operator decide. */
        if (rep.first_bad_nonzero && rep.valid_after_discard > 0u && !accept_discard) {
            fprintf(stderr, "bb_writer: refusing startup repair: bb_seg_%06u.wal is damaged at offset %llu "
                    "and repair would discard %llu valid records after it "
                    "(inspect with bb_recover; --accept-discard repairs anyway)\n",
                    highest_seen_id,
                    (unsigned long long)rep.repair_offset,
                    (unsigned long long)rep.valid_after_discard);
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return BB_EXIT_CORRUPT;
        }
        if (rep.discarded_tail_bytes > 0u) {
            if (bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, true, &rep, NULL, 0u, NULL) != 0) {
                fprintf(stderr, "bb_writer: startup repair failed: %s\n", strerror(errno));
                bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
                return 1;
            }
            if (rep.discarded_path[0] != '\0') {
                fprintf(stderr, "bb_writer: startup repair discarded_records=%llu discarded_tail_bytes=%llu "
                        "saved to %s\n",
                        (unsigned long long)rep.discarded_records,
                        (unsigned long long)rep.discarded_tail_bytes,
                        rep.discarded_path);
            }
        }
        if (highest_seen_id == UINT32_MAX) {
            fprintf(stderr, "bb_writer: segment ID space exhausted\n");
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 1;
        }
        if (remove_empty_last_segment_if_zero(dir, highest_seen_id) != 0) {
            fprintf(stderr, "bb_writer: cannot remove empty final segment %u: %s\n",
                    highest_seen_id, strerror(errno));
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 1;
        }

        /* Verify surviving directory passes STRICT (exit 0 or 2, never 3). */
        bb_recover_summary_t chk;
        if (bb_recover_dir(dir, BB_RECOVER_STRICT, false, &chk, NULL, 0u, NULL) != 0) {
            fprintf(stderr, "bb_writer: post-repair STRICT check I/O failed: %s\n", strerror(errno));
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 1;
        }
        if (chk.exit_code == BB_EXIT_CORRUPT) {
            fprintf(stderr, "bb_writer: post-repair STRICT check returned CORRUPT (exit 3)\n");
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return BB_EXIT_CORRUPT;
        }

        /* Always seal surviving previous segment + fsync dir BEFORE creating seg_id+1. */
        if (chk.last_seg_id > 0u) {
            if (bb_seal_existing_last_segment(dir, chk.last_seg_id) != 0) {
                fprintf(stderr, "bb_writer: refusing rotation; seal of surviving segment %u failed: %s\n",
                        chk.last_seg_id, strerror(errno));
                bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
                return 1;
            }
            prev_epoch = chk.last_epoch;
            prev_last_seq = chk.last_seq;
        }
        start_seg_id = highest_seen_id + 1u;
    } else {
        free(existing);
    }

    /* Wait for an active or non-empty producer SHM ring to appear.
     * By default, ignore stale completed rings (producer_done==1 && head==tail) so a leftover
     * ring from a prior run cannot cause a bogus committed=0 exit-0 run. */
    bb_shm_ring_t *ring = NULL;
    bool saw_stale_completed = false;
    uint64_t wait_deadline = mono_ns() + (uint64_t)wait_ring_ms * 1000000ULL;
    for (;;) {
        bb_shm_ring_t *cand = bb_ring_open(shm_name);
        if (cand != NULL) {
            bool is_stale_done = bb_ring_is_done(cand) && (bb_ring_size_approx(cand) == 0ULL);
            if (!is_stale_done || accept_completed) {
                ring = cand;
                break;
            }
            saw_stale_completed = true;
            bb_ring_close(cand, NULL);
        }
        if (stopping) {
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 0;
        }
        if (mono_ns() >= wait_deadline) {
            if (saw_stale_completed) {
                fprintf(stderr, "bb_writer: stale completed ring %s (no fresh producer within %u ms)\n",
                        shm_name, wait_ring_ms);
            } else {
                fprintf(stderr, "bb_writer: timed out waiting for ring %s (%s)\n",
                        shm_name, strerror(errno));
            }
            bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
            return 1;
        }
        sleep_ms(2u);
    }

    uint64_t cur_epoch = ring->ring_epoch;
    uint64_t cur_instance = bb_ring_instance(ring);
    uint64_t initial_prev_seq = (prev_epoch != 0ULL && cur_epoch == prev_epoch) ? prev_last_seq : 0ULL;

    bb_wal_writer_cfg_t cfg = {
        .dir = dir,
        .max_seg_bytes = seg_bytes,
        .max_segments = max_segments,
        .mode = mode,
        .sync_ms = sync_ms,
        .start_seg_id = start_seg_id,
        .ring_epoch = cur_epoch,
        .prev_last_seq = initial_prev_seq,
        .oracle_path = NULL,
        .has_oracle_fd = (oracle_fd >= 0),
        .oracle_fd = oracle_fd
    };

    bb_wal_writer_t writer;
    if (bb_wal_writer_init(&writer, &cfg) != 0) {
        fprintf(stderr, "bb_writer: bb_wal_writer_init failed: %s\n", strerror(errno));
        bb_cleanup_oracle_exclusive(&oracle_fd, oracle_path, oracle_has_stat ? &oracle_st : NULL);
        bb_ring_close(ring, NULL);
        return 1;
    }
    /* Ownership of oracle_fd transferred to writer. */
    oracle_fd = -1;

    /* The first nonempty append opens the segment. A completed empty
     * ring must not consume a retention slot or change the WAL. */
    bb_record_t *batch = (bb_record_t *)malloc(batch_size * sizeof(*batch));
    if (batch == NULL) {
        perror("malloc");
        bb_wal_writer_destroy(&writer);
        bb_ring_close(ring, NULL);
        return 1;
    }

    uint64_t t_start = mono_ns();
    uint64_t last_activity_ns = t_start;
    uint64_t last_epoch_poll_ns = t_start;
    int rc = 0;
    uint64_t stop_deadline = 0;
    bool stop_timeout = false;

    for (;;) {
        /* Check on every batch, including when the ring never runs dry.
         * Bound the producer handshake, not the final storage sync. */
        if (stopping) {
            if (!stop_deadline) {
                bb_ring_request_stop(ring);
                stop_deadline = mono_ns() + 2000000000ULL;
            }
            if (mono_ns() >= stop_deadline && !bb_ring_is_done(ring)) {
                stop_timeout = true;
                break;  /* still seal the written prefix and retain unacked slots */
            }
        }
        size_t skip = (writer.mode == BB_DUR_ODIRECT) ? writer.staged_count : 0u;
        size_t n = bb_ring_peek_batch_offset(ring, skip, batch, batch_size);
        if (n > 0u) {
            bool synced = false;
            size_t ack = 0u;
            if (bb_wal_writer_append_batch(&writer, batch, n, &ack, &synced) != 0) {
                if (ack > 0u) {
                    bb_ring_commit_tail(ring, ack);
                }
                /* Do NOT advance SHM tail past records that failed write/sync (or remain staged)! */
                fprintf(stderr, "bb_writer: append_batch failed (ack=%zu, unacked kept in SHM): %s\n",
                        ack, strerror(errno));
                rc = 1;
                break;
            }
            if (ack > 0u) {
                bb_ring_commit_tail(ring, ack);
            }
            last_activity_ns = mono_ns();
            continue;
        }

        /* Ring has no unstaged records; run periodic sync (flushes staged O_DIRECT block + PAD). */
        size_t sync_ack = 0u;
        if (bb_wal_writer_sync_if_needed(&writer, false, &sync_ack) != 0) {
            fprintf(stderr, "bb_writer: sync failed: %s\n", strerror(errno));
            rc = 1;
            break;
        }
        if (sync_ack > 0u) {
            bb_ring_commit_tail(ring, sync_ack);
            last_activity_ns = mono_ns();
        }

        uint64_t now = mono_ns();

        if (stopping) {
            if (!bb_ring_is_done(ring)) {
                sleep_ms(1);
                continue;
            }
            /* Acquire done before the last peek so a racing final push is visible. */
            if (bb_ring_peek_batch_offset(ring, writer.staged_count, batch, 1u)) continue;
            break;
        }

        /* Always re-check shm_name for a replacement producer (new epoch or instance)
         * both periodically AND immediately before exiting on producer_done. */
        bool force_epoch_check = bb_ring_is_done(ring);
        if (force_epoch_check || (now - last_epoch_poll_ns) >= 100000000ULL) {
            last_epoch_poll_ns = now;
            bb_shm_ring_t *probe = bb_ring_open(shm_name);
            if (probe != NULL) {
                if (bb_ring_replaced(probe, cur_epoch, cur_instance)) {
                    /* 1. Drain old ring until head == tail or producer_done (bounded 250 ms). */
                    uint64_t drain_deadline = mono_ns() + 250000000ULL;
                    while (mono_ns() < drain_deadline) {
                        size_t dskip = (writer.mode == BB_DUR_ODIRECT) ? writer.staged_count : 0u;
                        size_t m = bb_ring_peek_batch_offset(ring, dskip, batch, batch_size);
                        if (m > 0u) {
                            size_t mack = 0u;
                            if (bb_wal_writer_append_batch(&writer, batch, m, &mack, NULL) != 0) {
                                if (mack > 0u) bb_ring_commit_tail(ring, mack);
                                fprintf(stderr, "bb_writer: drain append failed: %s\n", strerror(errno));
                                bb_ring_close(probe, NULL);
                                rc = 1;
                                goto done;
                            }
                            if (mack > 0u) {
                                bb_ring_commit_tail(ring, mack);
                            }
                            continue;
                        }
                        if (bb_ring_is_done(ring)) {
                            /* Final check after observing done so late pushes are drained. */
                            size_t fskip = (writer.mode == BB_DUR_ODIRECT) ? writer.staged_count : 0u;
                            if (bb_ring_peek_batch_offset(ring, fskip, batch, 1u) > 0u) {
                                continue;
                            }
                            break;
                        }
                        sleep_ms(1u);
                    }
                    /* 2. Seal old segment (flushes staged O_DIRECT + fdatasync even in none mode)
                     *    and commit seal_ack strictly to the OLD ring's tail. */
                    size_t seal_ack = 0u;
                    if (bb_wal_writer_seal_current(&writer, &seal_ack) != 0) {
                        fprintf(stderr, "bb_writer: epoch seal failed: %s\n", strerror(errno));
                        bb_ring_close(probe, NULL);
                        rc = 1;
                        goto done;
                    }
                    if (seal_ack > 0u) {
                        bb_ring_commit_tail(ring, seal_ack);
                    }
                    /* 3. Swap mapping. A new epoch restarts the sequence. The same epoch
                     *    continues it, so carry the last sequence for gap detection. */
                    uint64_t next_epoch = probe->ring_epoch;
                    uint64_t next_instance = bb_ring_instance(probe);
                    uint64_t carry_seq = 0ULL;
                    if (next_epoch == cur_epoch) {
                        carry_seq = (writer.last_seq != 0ULL) ? writer.last_seq : writer.prev_last_seq;
                    }
                    fprintf(stderr, "bb_writer: switching ring: epoch %llu -> %llu, instance %016llx -> %016llx\n",
                            (unsigned long long)cur_epoch, (unsigned long long)next_epoch,
                            (unsigned long long)cur_instance, (unsigned long long)next_instance);
                    cur_epoch = next_epoch;
                    cur_instance = next_instance;
                    if (bb_wal_writer_open_next_seg(&writer, cur_epoch, carry_seq) != 0) {
                        fprintf(stderr, "bb_writer: epoch rotate failed: %s\n", strerror(errno));
                        bb_ring_close(probe, NULL);
                        rc = 1;
                        goto done;
                    }
                    bb_ring_close(ring, NULL);
                    ring = probe;
                    last_activity_ns = mono_ns();
                    last_epoch_poll_ns = last_activity_ns;
                    continue;
                }
                bb_ring_close(probe, NULL);
            }
        }

        if (bb_ring_is_done(ring)) {
            /* Double-check ring has no unstaged records before exiting. */
            size_t eskip = (writer.mode == BB_DUR_ODIRECT) ? writer.staged_count : 0u;
            if (bb_ring_peek_batch_offset(ring, eskip, batch, 1u) > 0u) {
                continue;
            }
            if (exit_on_idle_ms > 0u &&
                (now - last_activity_ns) >= ((uint64_t)exit_on_idle_ms * 1000000ULL)) {
                break;
            }
            if (exit_on_idle_ms == 0u) {
                break;
            }
        } else if (exit_on_idle_ms > 0u &&
                   (now - last_activity_ns) >= ((uint64_t)exit_on_idle_ms * 1000000ULL)) {
            break;
        }

        sleep_ms(1u);
    }

done:
    if (rc == 0) {
        size_t final_ack = 0u;
        if (bb_wal_writer_seal_current(&writer, &final_ack) != 0) {
            fprintf(stderr, "bb_writer: final seal failed: %s\n", strerror(errno));
            rc = 1;
        } else if (final_ack > 0u) {
            bb_ring_commit_tail(ring, final_ack);
        }
    }

    if (rc == 0) {
        /* Assert exact latency accounting invariant: every committed telemetry record
         * (excluding PAD) appears exactly once in both write_ret_hist and commit_hist. */
        if (writer.written_records != writer.synced_records ||
            writer.synced_records != writer.committed_records ||
            writer.write_ret_hist.count != writer.committed_records ||
            writer.commit_hist.count != writer.committed_records ||
            writer.staged_count != 0u ||
            writer.unsynced_count != 0u) {
            fprintf(stderr,
                    "bb_writer: latency accounting invariant FAILED "
                    "(committed=%llu write_ret_cnt=%llu commit_cnt=%llu staged=%zu unsynced=%zu)\n",
                    (unsigned long long)writer.committed_records,
                    (unsigned long long)writer.write_ret_hist.count,
                    (unsigned long long)writer.commit_hist.count,
                    writer.staged_count,
                    writer.unsynced_count);
            rc = 1;
        }
    }

    if (rc == 0 && bb_fsync_retry(writer.dir_fd) != 0) {
        perror("bb_writer: final directory sync");
        rc = 1;
    }
    if (stop_timeout) {
        fprintf(stderr, "bb_writer: shutdown timeout waiting for producer_done; check ring before restart\n");
        rc = 1;
    }
    double elapsed_s = (double)(mono_ns() - t_start) / 1e9;
    printf("{\"role\":\"writer\",\"mode\":\"%s\",\"committed\":%llu,\"written\":%llu,"
           "\"synchronized\":%llu,\"pending\":%llu,"
           "\"pad_records\":%llu,\"bytes_written\":%llu,\"last_seg_id\":%u,"
           "\"last_written_seq\":%llu,\"last_synced_seq\":%llu,\"committed_evps\":%.1f,"
           "\"elapsed_s\":%.3f,\"write_ret_count\":%llu,\"write_ret_p50_ns\":%llu,"
           "\"write_ret_p99_ns\":%llu,\"commit_count\":%llu,\"commit_p50_ns\":%llu,"
           "\"commit_p99_ns\":%llu,\"commit_p999_ns\":%llu,\"commit_overflow\":%llu,"
           "\"commit_max_ns\":%llu,\"seal_count\":%llu,\"seal_p50_ns\":%llu,"
           "\"seal_max_ns\":%llu,\"blk_align\":%zu,\"rc\":%d}\n",
           durability_name(mode),
           (unsigned long long)writer.committed_records,
           (unsigned long long)writer.written_records,
           (unsigned long long)writer.synced_records,
           (unsigned long long)(writer.written_records - writer.synced_records),
           (unsigned long long)writer.pad_records,
           (unsigned long long)writer.bytes_written,
           writer.seg_id,
           (unsigned long long)writer.last_written_seq,
           (unsigned long long)writer.last_synced_seq,
           (elapsed_s > 0.0) ? ((double)writer.committed_records / elapsed_s) : 0.0,
           elapsed_s,
           (unsigned long long)writer.write_ret_hist.count,
           (unsigned long long)bb_hist_quantile(&writer.write_ret_hist, 0.50),
           (unsigned long long)bb_hist_quantile(&writer.write_ret_hist, 0.99),
           (unsigned long long)writer.commit_hist.count,
           (unsigned long long)bb_hist_quantile(&writer.commit_hist, 0.50),
           (unsigned long long)bb_hist_quantile(&writer.commit_hist, 0.99),
           (unsigned long long)bb_hist_quantile(&writer.commit_hist, 0.999),
           (unsigned long long)writer.commit_hist.overflow_count,
           (unsigned long long)writer.commit_hist.max_ns,
           (unsigned long long)writer.seal_hist.count,
           (unsigned long long)bb_hist_quantile(&writer.seal_hist, 0.50),
           (unsigned long long)writer.seal_hist.max_ns,
           writer.blk_align,
           rc);
    fflush(stdout);

    free(batch);
    bb_wal_writer_destroy(&writer);
    bb_ring_close(ring, NULL);
    return rc;
}
