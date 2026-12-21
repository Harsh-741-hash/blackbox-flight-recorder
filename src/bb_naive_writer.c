/* Deliberately weak reference baseline writer — NOT a competitor.
 * Same 64-byte record layout, plain fwrite() + fflush(), NO CRC checks,
 * NO fdatasync(), NO PAD records, NO seal-before-rotate, NO dir fsync.
 *
 * File safety only: uses exclusive creation (O_CREAT|O_EXCL|O_NOFOLLOW)
 * and picks highest_existing_seg_id + 1 so it never overwrites existing
 * WAL segments, discarded evidence, or oracle targets. */

#include "bb_parse.h"
#include "latency_hist.h"
#include "shm_ring.h"
#include "wal_io.h"

#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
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
            "Usage: %s --dir <out_dir> [--name /bb_ring] [--batch N] "
            "[--seg-bytes N] [--oracle PATH] [--exit-on-idle MS] [--wait-ring MS]\n",
            prog);
}

static FILE *open_naive_seg_excl(const char *dir, uint32_t seg_id) {
    char path[512];
    if (bb_format_seg_path(path, sizeof(path), dir, seg_id) != 0) {
        errno = ENAMETOOLONG;
        return NULL;
    }
    int flags = O_CREAT | O_EXCL | O_WRONLY;
#if defined(O_NOFOLLOW)
    flags |= O_NOFOLLOW;
#endif
    int fd = open(path, flags, 0644);
    if (fd < 0) {
        return NULL;
    }
    FILE *fp = fdopen(fd, "wb");
    if (fp == NULL) {
        int saved = errno;
        close(fd);
        errno = saved;
        return NULL;
    }
    return fp;
}

static FILE *open_naive_oracle_excl(const char *oracle_path) {
    int fd = -1;
    if (bb_open_oracle_exclusive(oracle_path, &fd) != 0) {
        return NULL;
    }
    FILE *fp = fdopen(fd, "wb");
    if (fp == NULL) {
        int saved = errno;
        close(fd);
        errno = saved;
        return NULL;
    }
    return fp;
}

static void cleanup_oracle_fp(FILE **fp_io, const char *oracle_path,
                             const struct stat *created_st, bool has_stat) {
    (void)oracle_path;
    (void)created_st;
    (void)has_stat;
    /* Close stream only; never unlink by pathname to avoid deleting a replaced file. */
    if (fp_io != NULL && *fp_io != NULL) {
        (void)fclose(*fp_io);
        *fp_io = NULL;
    }
}

int main(int argc, char **argv) {
    const char *dir = NULL;
    const char *shm_name = BB_RING_DEFAULT_NAME;
    const char *oracle_path = NULL;
    size_t batch_size = 64u;
    uint64_t seg_bytes = BB_DEFAULT_SEG_BYTES;
    uint32_t exit_on_idle_ms = 0u; /* 0 = wait while producer is alive */
    uint32_t wait_ring_ms = 5000u;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--dir") == 0 && i + 1 < argc) {
            dir = argv[++i];
        } else if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
            shm_name = argv[++i];
        } else if (strcmp(argv[i], "--batch") == 0 && i + 1 < argc) {
            if (!bb_parse_size(argv[++i], &batch_size, 1u, 1024u)) {
                fprintf(stderr, "bb_naive_writer: invalid --batch\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--seg-bytes") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &seg_bytes, BB_RECORD_SIZE, UINT64_MAX)) {
                fprintf(stderr, "bb_naive_writer: invalid --seg-bytes\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--oracle") == 0 && i + 1 < argc) {
            oracle_path = argv[++i];
        } else if (strcmp(argv[i], "--exit-on-idle") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &exit_on_idle_ms, 0u, UINT32_MAX)) {
                fprintf(stderr, "bb_naive_writer: invalid --exit-on-idle\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--wait-ring") == 0 && i + 1 < argc) {
            if (!bb_parse_u32(argv[++i], &wait_ring_ms, 0u, UINT32_MAX)) {
                fprintf(stderr, "bb_naive_writer: invalid --wait-ring\n");
                return 1;
            }
        } else {
            print_usage(argv[0]);
            return 1;
        }
    }

    if (dir == NULL || dir[0] == '\0') {
        print_usage(argv[0]);
        return 1;
    }

    /* Validate & exclusively open oracle BEFORE touching output directory or SHM. */
    FILE *oracle_fp = NULL;
    struct stat oracle_st;
    bool oracle_has_stat = false;
    if (oracle_path != NULL && oracle_path[0] != '\0') {
        oracle_fp = open_naive_oracle_excl(oracle_path);
        if (oracle_fp == NULL) {
            fprintf(stderr, "bb_naive_writer: cannot open oracle '%s': %s\n",
                    oracle_path, strerror(errno));
            return 1;
        }
        if (fstat(fileno(oracle_fp), &oracle_st) != 0) {
            fprintf(stderr, "bb_naive_writer: fstat oracle '%s' failed: %s\n",
                    oracle_path, strerror(errno));
            cleanup_oracle_fp(&oracle_fp, NULL, NULL, false);
            return 1;
        }
        oracle_has_stat = true;
    }

    if (mkdir(dir, 0755) != 0 && errno != EEXIST) {
        perror("mkdir");
        cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
        return 1;
    }

    /* Never overwrite existing segments: pick highest_existing_id + 1. */
    uint32_t seg_id = 1u;
    bb_seg_entry_t *existing = NULL;
    size_t n_existing = 0u;
    if (bb_list_segments(dir, &existing, &n_existing) != 0) {
        perror("bb_naive_writer: list segments");
        cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
        return 1;
    }
    if (n_existing > 0u) {
        uint32_t highest = existing[n_existing - 1u].segment_id;
        free(existing);
        if (highest == UINT32_MAX) {
            fprintf(stderr, "bb_naive_writer: segment ID space exhausted\n");
            cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
            return 1;
        }
        seg_id = highest + 1u;
    } else {
        free(existing);
    }

    bb_shm_ring_t *ring = NULL;
    uint64_t wait_deadline = mono_ns() + (uint64_t)wait_ring_ms * 1000000ULL;
    for (;;) {
        ring = bb_ring_open(shm_name);
        if (ring != NULL) {
            break;
        }
        if (mono_ns() >= wait_deadline) {
            fprintf(stderr, "bb_naive_writer: timed out waiting for ring %s\n", shm_name);
            cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
            return 1;
        }
        sleep_ms(2u);
    }

    FILE *fp = open_naive_seg_excl(dir, seg_id);
    if (fp == NULL) {
        fprintf(stderr, "bb_naive_writer: cannot create segment %u: %s\n",
                seg_id, strerror(errno));
        cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
        bb_ring_close(ring, NULL);
        return 1;
    }

    bb_record_t *batch = (bb_record_t *)malloc(batch_size * sizeof(*batch));
    if (batch == NULL) {
        perror("malloc");
        fclose(fp);
        cleanup_oracle_fp(&oracle_fp, oracle_path, &oracle_st, oracle_has_stat);
        bb_ring_close(ring, NULL);
        return 1;
    }

    bb_latency_hist_t flush_hist;
    bb_hist_init(&flush_hist);

    uint64_t t_start = mono_ns();
    uint64_t last_activity_ns = t_start;
    uint64_t written_records = 0ULL;
    uint64_t bytes_written = 0ULL;
    uint64_t bytes_in_seg = 0ULL;
    uint64_t last_seq = 0ULL;
    int rc = 0;

    for (;;) {
        size_t n = bb_ring_peek_batch(ring, batch, batch_size);
        if (n > 0u) {
            if (bytes_in_seg + n * BB_RECORD_SIZE > seg_bytes && bytes_in_seg > 0u) {
                /* Deliberately NO fdatasync and NO dir fsync before rotating */
                if (fclose(fp) != 0) {
                    fprintf(stderr, "bb_naive_writer: fclose failed on rotation: %s\n", strerror(errno));
                    fp = NULL;
                    rc = 1;
                    break;
                }
                fp = NULL;
                if (seg_id == UINT32_MAX) {
                    fprintf(stderr, "bb_naive_writer: segment ID space exhausted\n");
                    rc = 1;
                    break;
                }
                seg_id++;
                bytes_in_seg = 0ULL;
                fp = open_naive_seg_excl(dir, seg_id);
                if (fp == NULL) {
                    fprintf(stderr, "bb_naive_writer: cannot create rotated segment %u: %s\n",
                            seg_id, strerror(errno));
                    rc = 1;
                    break;
                }
            }
            /* Deliberately NO CRC check and NO header/PAD framing */
            size_t nw = fwrite(batch, BB_RECORD_SIZE, n, fp);
            if (nw != n || ferror(fp) || fflush(fp) != 0) {
                fprintf(stderr, "bb_naive_writer: fwrite/fflush failed: %s\n", strerror(errno));
                rc = 1;
                break;
            }
            uint64_t done = mono_ns();
            for (size_t i = 0; i < n; i++) {
                uint64_t dt = (done >= batch[i].ts_mono_ns) ? (done - batch[i].ts_mono_ns) : 0ULL;
                bb_hist_record(&flush_hist, dt);
            }
            bb_ring_commit_tail(ring, n);
            written_records += n;
            bytes_written += n * BB_RECORD_SIZE;
            bytes_in_seg += n * BB_RECORD_SIZE;
            last_seq = batch[n - 1u].seq;
            if (oracle_fp != NULL) {
                if (fprintf(oracle_fp, "synced_seq=%llu\n", (unsigned long long)last_seq) < 0 ||
                    fflush(oracle_fp) != 0) {
                    fprintf(stderr, "bb_naive_writer: oracle write/fflush failed: %s\n", strerror(errno));
                    rc = 1;
                    break;
                }
            }
            last_activity_ns = done;
            continue;
        }

        if (bb_ring_is_done(ring)) {
            if (bb_ring_peek_batch(ring, batch, 1u) > 0u) {
                continue;
            }
            if (exit_on_idle_ms == 0u ||
                (mono_ns() - last_activity_ns) >= ((uint64_t)exit_on_idle_ms * 1000000ULL)) {
                break;
            }
        } else if (exit_on_idle_ms > 0u &&
                   (mono_ns() - last_activity_ns) >= ((uint64_t)exit_on_idle_ms * 1000000ULL)) {
            break;
        }
        sleep_ms(1u);
    }

    if (fp != NULL) {
        if (fclose(fp) != 0 && rc == 0) {
            fprintf(stderr, "bb_naive_writer: final fclose failed: %s\n", strerror(errno));
            rc = 1;
        }
        fp = NULL;
    }
    if (oracle_fp != NULL) {
        if (fclose(oracle_fp) != 0 && rc == 0) {
            fprintf(stderr, "bb_naive_writer: oracle fclose failed: %s\n", strerror(errno));
            rc = 1;
        }
        oracle_fp = NULL;
    }
    double elapsed_s = (double)(mono_ns() - t_start) / 1e9;
    printf("{\"role\":\"naive_writer\",\"mode\":\"naive\",\"committed\":%llu,"
           "\"pad_records\":0,\"bytes_written\":%llu,\"last_seg_id\":%u,"
           "\"last_written_seq\":%llu,\"committed_evps\":%.1f,\"elapsed_s\":%.3f,"
           "\"fflush_p50_ns\":%llu,\"fflush_p99_ns\":%llu,\"fflush_p999_ns\":%llu,"
           "\"fflush_overflow\":%llu,\"fflush_max_ns\":%llu,\"rc\":%d}\n",
           (unsigned long long)written_records,
           (unsigned long long)bytes_written,
           seg_id,
           (unsigned long long)last_seq,
           (elapsed_s > 0.0) ? ((double)written_records / elapsed_s) : 0.0,
           elapsed_s,
           (unsigned long long)bb_hist_quantile(&flush_hist, 0.50),
           (unsigned long long)bb_hist_quantile(&flush_hist, 0.99),
           (unsigned long long)bb_hist_quantile(&flush_hist, 0.999),
           (unsigned long long)flush_hist.overflow_count,
           (unsigned long long)flush_hist.max_ns,
           rc);
    fflush(stdout);

    free(batch);
    bb_ring_close(ring, NULL);
    return rc;
}
