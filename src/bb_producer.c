#include "bb_parse.h"
#include "crc32c.h"
#include "latency_hist.h"
#include "shm_ring.h"

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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

static void sleep_until_ns(uint64_t target_ns) {
    struct timespec ts;
    ts.tv_sec = (time_t)(target_ns / 1000000000ULL);
    ts.tv_nsec = (long)(target_ns % 1000000000ULL);
    while (!stopping && clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL) == EINTR) {
    }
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

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage: %s [--name /bb_ring] [--rate EVPS] [--duration SEC | --count N | --continuous] "
            "[--epoch E] [--continue-seq N] [--cpu CORE] [--crc auto|sw|hw] [--unlink-on-exit]\n",
            prog);
}

static void build_telemetry_record(bb_record_t *rec, uint64_t seq, uint64_t ts_ns) {
    memset(rec, 0, sizeof(*rec));
    rec->magic = BB_REC_MAGIC;
    rec->event_type = (seq % 1000ULL == 0ULL) ? BB_EVT_HEARTBEAT :
                      (seq % 500ULL == 0ULL)  ? BB_EVT_FAULT : BB_EVT_TELEM;
    rec->flags = (rec->event_type == BB_EVT_FAULT) ? BB_FLAG_FAULT_ACTIVE : 0u;
    rec->seq = seq;
    rec->ts_mono_ns = ts_ns;

    /* Made-up vehicle telemetry that depends only on the sequence number. */
    int32_t phase = (int32_t)(seq % 1000ULL) - 500;
    rec->accel_mg[0] = phase * 2;
    rec->accel_mg[1] = -phase;
    rec->accel_mg[2] = 981 + (phase / 50);
    rec->gyro_mdps[0] = phase * 10;
    rec->gyro_mdps[1] = -(phase * 5);
    rec->gyro_mdps[2] = (int32_t)((seq * 7ULL) % 36000ULL);
    rec->speed_cmps = (uint32_t)(1200u + (seq % 2500u));
    rec->rpm = (uint16_t)(3000u + (seq % 4500u));
    rec->voltage_mv = (uint16_t)(14800u - (seq % 300u));
    rec->temp_ddegc = (int16_t)(380 + (int16_t)(seq % 120u));
    rec->status_bits = (uint16_t)((rec->event_type == BB_EVT_FAULT) ? 0x0001u : 0x0000u);
    rec->crc32c = bb_crc32c(rec, 60u);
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
    const char *shm_name = BB_RING_DEFAULT_NAME;
    uint64_t rate = BB_DEFAULT_RATE_EVPS;
    double duration_s = 0.0;
    uint64_t count_limit = 0ULL;
    uint64_t epoch = 0ULL;
    uint64_t continue_seq = 0ULL;
    int cpu_core = -1;
    bool continuous = false;
    bool unlink_on_exit = false;
    bb_crc_mode_t crc_mode = BB_CRC_AUTO;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
            shm_name = argv[++i];
        } else if (strcmp(argv[i], "--rate") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &rate, 1ULL, UINT64_MAX)) {
                fprintf(stderr, "bb_producer: invalid --rate\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--duration") == 0 && i + 1 < argc) {
            if (!bb_parse_pos_double(argv[++i], &duration_s)) {
                fprintf(stderr, "bb_producer: invalid --duration\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--continuous") == 0) {
            continuous = true;
        } else if (strcmp(argv[i], "--count") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &count_limit, 1ULL, UINT64_MAX)) {
                fprintf(stderr, "bb_producer: invalid --count\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--epoch") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &epoch, 0ULL, UINT64_MAX)) {
                fprintf(stderr, "bb_producer: invalid --epoch\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--continue-seq") == 0 && i + 1 < argc) {
            if (!bb_parse_u64(argv[++i], &continue_seq, 0ULL, UINT64_MAX)) {
                fprintf(stderr, "bb_producer: invalid --continue-seq\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--cpu") == 0 && i + 1 < argc) {
            if (!bb_parse_cpu(argv[++i], &cpu_core)) {
                fprintf(stderr, "bb_producer: invalid --cpu\n");
                return 1;
            }
        } else if (strcmp(argv[i], "--unlink-on-exit") == 0) {
            unlink_on_exit = true;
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

    if (rate == 0ULL) {
        fprintf(stderr, "bb_producer: --rate must be > 0\n");
        return 1;
    }
    if (continuous && (duration_s > 0.0 || count_limit)) {
        print_usage(argv[0]);
        return 1;
    }
    if (!continuous && duration_s <= 0.0 && count_limit == 0ULL) {
        duration_s = 5.0;
    }

    bb_crc32c_init();
    if (bb_crc32c_set_mode(crc_mode) != 0) {
        fprintf(stderr, "bb_producer: requested CRC mode unavailable on this CPU\n");
        return 1;
    }

    if (cpu_core >= 0 && pin_cpu(cpu_core) != 0) {
        fprintf(stderr, "bb_producer: warning: failed to pin to CPU %d: %s\n",
                cpu_core, strerror(errno));
    }

    bb_shm_ring_t *ring = bb_ring_create(shm_name, epoch);
    if (ring == NULL) {
        fprintf(stderr, "bb_producer: bb_ring_create(%s) failed: %s\n", shm_name, strerror(errno));
        return 1;
    }

    bb_latency_hist_t enq_hist;
    bb_hist_init(&enq_hist);

    uint64_t t_start = mono_ns();
    uint64_t t_end = (duration_s > 0.0) ? (t_start + (uint64_t)(duration_s * 1e9)) : 0ULL;
    uint64_t seq = continue_seq;
    uint64_t offered = 0ULL;
    uint64_t enqueued = 0ULL;
    uint64_t dropped = 0ULL;
    const double ns_per_ev = 1e9 / (double)rate;

    bb_record_t rec;
    while (!stopping && !bb_ring_stop_requested(ring)) {
        if (count_limit > 0ULL && offered >= count_limit) {
            break;
        }
        uint64_t target_ns = t_start + (uint64_t)((double)offered * ns_per_ev);
        uint64_t now = mono_ns();
        if (t_end > 0ULL && now >= t_end) {
            break;
        }
        /* The duration window is [start, end). Never wait for a slot
         * beyond the deadline or offer the event at exactly end. */
        if (t_end && target_ns >= t_end) {
            sleep_until_ns(t_end);
            break;
        }
        if (target_ns > now) {
            uint64_t ahead = target_ns - now;
            if (ahead >= 100000ULL) { /* Sleep only when ahead by >= 100 us */
                sleep_until_ns(target_ns - 25000ULL);
            }
            while (!stopping && mono_ns() < target_ns) {
            }
        }

        if (stopping || bb_ring_stop_requested(ring)) break;
        uint64_t ts_ev = mono_ns();
        if (t_end && ts_ev >= t_end) break;
        seq++;
        offered++;
        build_telemetry_record(&rec, seq, ts_ev);
        if (bb_ring_push(ring, &rec)) {
            enqueued++;
            bb_hist_record(&enq_hist, mono_ns() - ts_ev);
        } else {
            dropped++;
        }
    }

    bb_ring_mark_done(ring);
    double elapsed_s = (double)(mono_ns() - t_start) / 1e9;

    printf("{\"role\":\"producer\",\"ring_name\":\"%s\",\"ring_epoch\":%llu,"
           "\"offered\":%llu,\"enqueued\":%llu,\"dropped\":%llu,\"last_offered_seq\":%llu,"
           "\"offered_evps\":%.1f,\"enqueued_evps\":%.1f,\"elapsed_s\":%.3f,"
           "\"enq_p50_ns\":%llu,\"enq_p99_ns\":%llu,\"enq_p999_ns\":%llu,"
           "\"enq_overflow\":%llu,\"enq_max_ns\":%llu}\n",
           shm_name,
           (unsigned long long)ring->ring_epoch,
           (unsigned long long)offered,
           (unsigned long long)enqueued,
           (unsigned long long)dropped,
           (unsigned long long)seq,
           (elapsed_s > 0.0) ? ((double)offered / elapsed_s) : 0.0,
           (elapsed_s > 0.0) ? ((double)enqueued / elapsed_s) : 0.0,
           elapsed_s,
           (unsigned long long)bb_hist_quantile(&enq_hist, 0.50),
           (unsigned long long)bb_hist_quantile(&enq_hist, 0.99),
           (unsigned long long)bb_hist_quantile(&enq_hist, 0.999),
           (unsigned long long)enq_hist.overflow_count,
           (unsigned long long)enq_hist.max_ns);
    fflush(stdout);

    bb_ring_close(ring, unlink_on_exit ? shm_name : NULL);
    return 0;
}
