#include "crc32c.h"
#include "shm_ring.h"

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static bb_shm_ring_t *alloc_aligned_ring(void) {
    void *ptr = NULL;
    size_t align = _Alignof(bb_shm_ring_t);
    if (align < sizeof(void *)) {
        align = sizeof(void *);
    }
    int rc = posix_memalign(&ptr, align, sizeof(bb_shm_ring_t));
    if (rc != 0 || ptr == NULL) {
        fprintf(stderr, "FAIL: posix_memalign(align=%zu, size=%zu) rc=%d (%s)\n",
                align, sizeof(bb_shm_ring_t), rc, strerror(rc));
        exit(1);
    }
    if (((uintptr_t)ptr % align) != 0u) {
        fprintf(stderr, "FAIL: ring pointer %p is not aligned to %zu bytes\n", ptr, align);
        free(ptr);
        exit(1);
    }
    memset(ptr, 0, sizeof(bb_shm_ring_t));
    return (bb_shm_ring_t *)ptr;
}

#if defined(__linux__)
static int pin_and_verify_core(int core_id, const char *role) {
    cpu_set_t req;
    CPU_ZERO(&req);
    CPU_SET(core_id, &req);

    int rc = pthread_setaffinity_np(pthread_self(), sizeof(req), &req);
    if (rc != 0) {
        fprintf(stderr, "FAIL: %s pthread_setaffinity_np(core=%d) rc=%d (%s)\n",
                role, core_id, rc, strerror(rc));
        exit(1);
    }

    cpu_set_t actual;
    CPU_ZERO(&actual);
    rc = pthread_getaffinity_np(pthread_self(), sizeof(actual), &actual);
    if (rc != 0) {
        fprintf(stderr, "FAIL: %s pthread_getaffinity_np rc=%d (%s)\n",
                role, rc, strerror(rc));
        exit(1);
    }
    if (CPU_COUNT(&actual) != 1 || !CPU_ISSET(core_id, &actual)) {
        fprintf(stderr, "FAIL: %s affinity verification failed (requested=%d count=%d isset=%d)\n",
                role, core_id, CPU_COUNT(&actual), CPU_ISSET(core_id, &actual));
        exit(1);
    }

    int running_cpu = sched_getcpu();
    if (running_cpu < 0) {
        fprintf(stderr, "FAIL: %s sched_getcpu() failed: %s\n", role, strerror(errno));
        exit(1);
    }
    if (running_cpu != core_id) {
        /* Give scheduler one tick after pinning */
        sched_yield();
        running_cpu = sched_getcpu();
    }
    return running_cpu;
}
#else
static int pin_and_verify_core(int core_id, const char *role) {
    (void)role;
    return core_id;
}
#endif

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static void fill_record(bb_record_t *rec, uint64_t seq) {
    memset(rec, 0, sizeof(*rec));
    rec->magic = BB_REC_MAGIC;
    rec->event_type = BB_EVT_TELEM;
    rec->seq = seq;
    rec->ts_mono_ns = seq * 1000ULL;
    rec->accel_mg[0] = (int32_t)(seq & 0xFFFFu);
    rec->accel_mg[1] = -(int32_t)((seq >> 4) & 0xFFFFu);
    rec->accel_mg[2] = 1000;
    rec->gyro_mdps[0] = (int32_t)(seq ^ 0x5A5Au);
    rec->speed_cmps = (uint32_t)(seq * 3ULL);
    rec->rpm = (uint16_t)(seq % 9000ULL);
    rec->voltage_mv = 12400u;
    rec->temp_ddegc = 425;
    rec->status_bits = (uint16_t)(seq & 0xFFu);
    rec->crc32c = bb_crc32c(rec, 60u);
}

static int verify_record_count(const bb_record_t *rec, uint64_t expected_seq,
                               uint64_t *seq_errors, uint64_t *crc_errors) {
    int ok = 1;
    if (rec->magic != BB_REC_MAGIC ||
        rec->event_type != BB_EVT_TELEM ||
        rec->seq != expected_seq ||
        rec->ts_mono_ns != expected_seq * 1000ULL ||
        rec->accel_mg[2] != 1000 ||
        rec->voltage_mv != 12400u) {
        (*seq_errors)++;
        ok = 0;
    }
    if (rec->crc32c != bb_crc32c(rec, 60u)) {
        (*crc_errors)++;
        ok = 0;
    }
    if (!ok) {
        fprintf(stderr, "FAIL: corrupted/reordered record seq=%llu expected=%llu magic=0x%x\n",
                (unsigned long long)rec->seq,
                (unsigned long long)expected_seq,
                rec->magic);
        exit(1);
    }
    return ok;
}

typedef struct {
    bb_shm_ring_t *ring;
    uint64_t count;
    int req_core;
    int actual_cpu_start;
    int actual_cpu_end;
    /* Producer counters */
    uint64_t enqueue_attempts;
    uint64_t push_retries;
    uint64_t enqueued;
    /* Consumer counters */
    uint64_t delivered;
    uint64_t seq_errors;
    uint64_t crc_errors;
} worker_arg_t;

static void *producer_fn(void *arg) {
    worker_arg_t *w = (worker_arg_t *)arg;
    w->actual_cpu_start = pin_and_verify_core(w->req_core, "producer");

    uint64_t deadline = mono_ns() + 20000000000ULL; /* 20 s bounded timeout */
    bb_record_t rec;
    for (uint64_t seq = 1; seq <= w->count; seq++) {
        fill_record(&rec, seq);
        for (;;) {
            if (mono_ns() >= deadline) {
                fprintf(stderr, "FAIL: producer timed out at seq=%llu/%llu\n",
                        (unsigned long long)seq, (unsigned long long)w->count);
                exit(1);
            }
            w->enqueue_attempts++;
            if (bb_ring_push(w->ring, &rec)) {
                w->enqueued++;
                break;
            }
            w->push_retries++;
            sched_yield();
        }
    }
#if defined(__linux__)
    w->actual_cpu_end = sched_getcpu();
#else
    w->actual_cpu_end = w->actual_cpu_start;
#endif
    bb_ring_mark_done(w->ring);
    return NULL;
}

static void *consumer_fn(void *arg) {
    worker_arg_t *w = (worker_arg_t *)arg;
    w->actual_cpu_start = pin_and_verify_core(w->req_core, "consumer");

    uint64_t deadline = mono_ns() + 20000000000ULL; /* 20 s bounded timeout */
    bb_record_t batch[64];
    uint64_t expected = 1;
    while (expected <= w->count) {
        size_t n = bb_ring_peek_batch(w->ring, batch, 64u);
        if (n == 0u) {
            if (mono_ns() >= deadline) {
                fprintf(stderr, "FAIL: consumer timed out at expected=%llu/%llu\n",
                        (unsigned long long)expected, (unsigned long long)w->count);
                exit(1);
            }
            sched_yield();
            continue;
        }
        for (size_t i = 0; i < n; i++) {
            (void)verify_record_count(&batch[i], expected++, &w->seq_errors, &w->crc_errors);
            w->delivered++;
        }
        bb_ring_commit_tail(w->ring, n);
    }
#if defined(__linux__)
    w->actual_cpu_end = sched_getcpu();
#else
    w->actual_cpu_end = w->actual_cpu_start;
#endif
    return NULL;
}

static void assert_ring_empty_and_consistent(const bb_shm_ring_t *ring,
                                             uint64_t expected_count,
                                             uint64_t enqueued,
                                             uint64_t delivered,
                                             uint64_t retries,
                                             const char *label) {
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_acquire);
    uint64_t dropped = bb_ring_dropped(ring);
    uint64_t remaining = (head >= tail) ? (head - tail) : UINT64_MAX;
    uint64_t permanently_lost = (expected_count >= delivered)
                                ? (expected_count - delivered)
                                : UINT64_MAX;

    if (enqueued != expected_count ||
        delivered != expected_count ||
        permanently_lost != 0ULL ||
        head != expected_count ||
        tail != expected_count ||
        remaining != 0ULL ||
        bb_ring_size_approx(ring) != 0ULL ||
        dropped != retries) {
        fprintf(stderr,
                "FAIL [%s]: expected=%llu enqueued=%llu delivered=%llu lost=%llu "
                "head=%llu tail=%llu remaining=%llu retries=%llu ring_dropped=%llu\n",
                label,
                (unsigned long long)expected_count,
                (unsigned long long)enqueued,
                (unsigned long long)delivered,
                (unsigned long long)permanently_lost,
                (unsigned long long)head,
                (unsigned long long)tail,
                (unsigned long long)remaining,
                (unsigned long long)retries,
                (unsigned long long)dropped);
        exit(1);
    }
}

static void test_full_and_drop_and_epoch(void) {
    bb_shm_ring_t *ring = alloc_aligned_ring();
    bb_ring_init_local(ring, 42ULL);

    if (!bb_ring_is_valid(ring)) {
        fprintf(stderr, "FAIL: ring invalid after init\n");
        free(ring);
        exit(1);
    }
    if (bb_ring_epoch_changed(ring, 42ULL) || !bb_ring_epoch_changed(ring, 43ULL)) {
        fprintf(stderr, "FAIL: epoch inequality check broken\n");
        free(ring);
        exit(1);
    }
    uint64_t first_instance = bb_ring_instance(ring);
    bool same_ring_replaced = bb_ring_replaced(ring, 42ULL, first_instance);
    bb_ring_init_local(ring, 42ULL);
    if (first_instance == 0ULL || bb_ring_instance(ring) == 0ULL || same_ring_replaced ||
        !bb_ring_replaced(ring, 42ULL, first_instance)) {
        fprintf(stderr, "FAIL: ring instance check broken\n");
        free(ring);
        exit(1);
    }

    bb_record_t rec;
    uint64_t attempts = 0;
    uint64_t failed_pushes = 0;
    uint64_t enqueued = 0;
    for (uint64_t i = 1; i <= BB_RING_CAPACITY; i++) {
        fill_record(&rec, i);
        attempts++;
        if (bb_ring_push(ring, &rec)) {
            enqueued++;
        } else {
            failed_pushes++;
        }
    }
    /* Next 10 pushes must fail (ring full) without corrupting stored slots */
    for (uint64_t i = 1; i <= 10; i++) {
        fill_record(&rec, BB_RING_CAPACITY + i);
        attempts++;
        if (bb_ring_push(ring, &rec)) {
            fprintf(stderr, "FAIL: push succeeded on full ring\n");
            free(ring);
            exit(1);
        }
        failed_pushes++;
    }
    uint64_t dropped_ctr = bb_ring_dropped(ring);
    if (failed_pushes != 10ULL || dropped_ctr != 10ULL || enqueued != BB_RING_CAPACITY) {
        fprintf(stderr, "FAIL: full-ring counters mismatch (failed=%llu dropped=%llu enqueued=%llu)\n",
                (unsigned long long)failed_pushes,
                (unsigned long long)dropped_ctr,
                (unsigned long long)enqueued);
        free(ring);
        exit(1);
    }

    /* Tail has not moved, so another peek of 5 must return the same 5 records */
    bb_record_t peeked[5];
    size_t n1 = bb_ring_peek_batch(ring, peeked, 5u);
    size_t n2 = bb_ring_peek_batch(ring, peeked, 5u);
    if (n1 != 5u || n2 != 5u || peeked[0].seq != 1ULL || peeked[4].seq != 5ULL) {
        fprintf(stderr, "FAIL: at-least-once peek shifted tail\n");
        free(ring);
        exit(1);
    }

    uint64_t delivered = 0;
    uint64_t seq_errors = 0;
    uint64_t crc_errors = 0;
    for (uint64_t i = 1; i <= BB_RING_CAPACITY; i++) {
        if (!bb_ring_pop(ring, &rec)) {
            fprintf(stderr, "FAIL: pop %llu returned empty\n", (unsigned long long)i);
            free(ring);
            exit(1);
        }
        (void)verify_record_count(&rec, i, &seq_errors, &crc_errors);
        delivered++;
    }
    if (bb_ring_pop(ring, &rec)) {
        fprintf(stderr, "FAIL: pop succeeded on empty ring\n");
        free(ring);
        exit(1);
    }
    assert_ring_empty_and_consistent(ring, BB_RING_CAPACITY, enqueued, delivered,
                                     failed_pushes, "full_drop_epoch");

    printf("PASS: full/drop/at-least-once/epoch "
           "(align=%zu addr_mod=%zu attempts=%llu enqueued=%llu failed=%llu ring_dropped=%llu delivered=%llu seq_err=%llu crc_err=%llu)\n",
           _Alignof(bb_shm_ring_t),
           (size_t)((uintptr_t)ring % _Alignof(bb_shm_ring_t)),
           (unsigned long long)attempts,
           (unsigned long long)enqueued,
           (unsigned long long)failed_pushes,
           (unsigned long long)dropped_ctr,
           (unsigned long long)delivered,
           (unsigned long long)seq_errors,
           (unsigned long long)crc_errors);
    free(ring);
}

static void test_cross_process_shm(const char *shm_name) {
    const uint64_t count = 200000ULL;
    bb_shm_ring_t *ring = bb_ring_create(shm_name, 1001ULL);
    if (!ring) {
        perror("bb_ring_create");
        exit(1);
    }

    pid_t pid = fork();
    if (pid < 0) {
        perror("fork");
        bb_ring_close(ring, shm_name);
        exit(1);
    }
    if (pid == 0) {
        bb_shm_ring_t *c_ring = bb_ring_open(shm_name);
        if (!c_ring) {
            perror("child bb_ring_open");
            _exit(2);
        }
        if (c_ring->ring_epoch != 1001ULL) {
            fprintf(stderr, "FAIL: child epoch mismatch\n");
            _exit(3);
        }
        bb_record_t batch[64];
        uint64_t expected = 1;
        uint64_t delivered = 0;
        uint64_t seq_errors = 0;
        uint64_t crc_errors = 0;
        uint64_t c_deadline = mono_ns() + 10000000000ULL; /* 10 s bounded timeout */
        while (expected <= count) {
            size_t n = bb_ring_peek_batch(c_ring, batch, 64u);
            if (n == 0u) {
                if (mono_ns() >= c_deadline) {
                    fprintf(stderr, "FAIL: child timed out (%llu/%llu)\n",
                            (unsigned long long)expected, (unsigned long long)count);
                    _exit(6);
                }
                if (bb_ring_is_done(c_ring)) {
                    n = bb_ring_peek_batch(c_ring, batch, 64u);
                    if (n == 0u) {
                        fprintf(stderr, "FAIL: child saw done before count (%llu/%llu)\n",
                                (unsigned long long)expected, (unsigned long long)count);
                        _exit(4);
                    }
                } else {
                    sched_yield();
                    continue;
                }
            }
            for (size_t i = 0; i < n; i++) {
                (void)verify_record_count(&batch[i], expected++, &seq_errors, &crc_errors);
                delivered++;
            }
            bb_ring_commit_tail(c_ring, n);
        }
        if (delivered != count || seq_errors != 0ULL || crc_errors != 0ULL) {
            _exit(5);
        }
        bb_ring_close(c_ring, NULL);
        _exit(0);
    }

    bb_record_t rec;
    uint64_t attempts = 0;
    uint64_t retries = 0;
    uint64_t enqueued = 0;
    uint64_t p_deadline = mono_ns() + 10000000000ULL; /* 10 s bounded timeout */
    for (uint64_t seq = 1; seq <= count; seq++) {
        fill_record(&rec, seq);
        for (;;) {
            if (mono_ns() >= p_deadline) {
                fprintf(stderr, "FAIL: parent timed out pushing seq=%llu\n", (unsigned long long)seq);
                kill(pid, SIGKILL);
                (void)waitpid(pid, NULL, 0);
                bb_ring_close(ring, shm_name);
                exit(1);
            }
            attempts++;
            if (bb_ring_push(ring, &rec)) {
                enqueued++;
                break;
            }
            retries++;
            sched_yield();
        }
    }
    bb_ring_mark_done(ring);

    int status = 0;
    uint64_t w_deadline = mono_ns() + 10000000000ULL;
    for (;;) {
        pid_t w = waitpid(pid, &status, WNOHANG);
        if (w == pid) {
            break;
        }
        if (w < 0 || mono_ns() >= w_deadline) {
            fprintf(stderr, "FAIL: waitpid timed out or failed\n");
            kill(pid, SIGKILL);
            (void)waitpid(pid, NULL, 0);
            bb_ring_close(ring, shm_name);
            exit(1);
        }
        usleep(1000);
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        fprintf(stderr, "FAIL: cross-process shm consumer failed (status=%d)\n", status);
        bb_ring_close(ring, shm_name);
        exit(1);
    }
    uint64_t final_tail = atomic_load_explicit(&ring->tail, memory_order_acquire);
    uint64_t dropped_ctr = bb_ring_dropped(ring);
    assert_ring_empty_and_consistent(ring, count, enqueued, final_tail, retries, "cross_process_shm");
    bb_ring_close(ring, shm_name);

    printf("PASS: cross-process shm_open (%s: attempts=%llu enqueued=%llu retries=%llu ring_dropped=%llu delivered=%llu lost=%llu remaining=0)\n",
           shm_name,
           (unsigned long long)attempts,
           (unsigned long long)enqueued,
           (unsigned long long)retries,
           (unsigned long long)dropped_ctr,
           (unsigned long long)final_tail,
           (unsigned long long)(count - final_tail));
}

int main(int argc, char **argv) {
    const char *shm_name = BB_RING_DEFAULT_NAME;
    uint64_t stress_count = 10000000ULL;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
            shm_name = argv[++i];
        } else if (strcmp(argv[i], "--count") == 0 && i + 1 < argc) {
            stress_count = strtoull(argv[++i], NULL, 10);
        } else {
            fprintf(stderr, "Usage: %s [--name /shm_name] [--count N]\n", argv[0]);
            return 1;
        }
    }

    bb_crc32c_init();
    test_full_and_drop_and_epoch();
    test_cross_process_shm(shm_name);

    /* In-process pthreads cross-core stress test (also runs cleanly under ASan/UBSan & TSan) */
    bb_shm_ring_t *ring = alloc_aligned_ring();
    bb_ring_init_local(ring, 7777ULL);

    long ncpus = sysconf(_SC_NPROCESSORS_ONLN);
    int prod_core = 0;
    int cons_core = (ncpus > 1) ? 1 : 0;

    worker_arg_t pa = { .ring = ring, .count = stress_count, .req_core = prod_core,
                        .actual_cpu_start = -1, .actual_cpu_end = -1 };
    worker_arg_t ca = { .ring = ring, .count = stress_count, .req_core = cons_core,
                        .actual_cpu_start = -1, .actual_cpu_end = -1 };

    pthread_t pt;
    pthread_t ct;
    uint64_t t0 = mono_ns();
    if (pthread_create(&ct, NULL, consumer_fn, &ca) != 0 ||
        pthread_create(&pt, NULL, producer_fn, &pa) != 0) {
        perror("pthread_create");
        free(ring);
        return 1;
    }
    pthread_join(pt, NULL);
    pthread_join(ct, NULL);
    uint64_t dt_ns = mono_ns() - t0;

    if (!bb_ring_is_done(ring)) {
        fprintf(stderr, "FAIL: producer_done not set\n");
        free(ring);
        return 1;
    }

    if (ncpus > 1 && (pa.actual_cpu_start == ca.actual_cpu_start ||
                      pa.actual_cpu_end == ca.actual_cpu_end ||
                      pa.actual_cpu_start != prod_core ||
                      pa.actual_cpu_end != prod_core ||
                      ca.actual_cpu_start != cons_core ||
                      ca.actual_cpu_end != cons_core)) {
        fprintf(stderr,
                "FAIL: distinct cross-core pinning not confirmed "
                "(ncpus=%ld prod_req=%d prod_cpu=%d->%d cons_req=%d cons_cpu=%d->%d)\n",
                ncpus, prod_core, pa.actual_cpu_start, pa.actual_cpu_end,
                cons_core, ca.actual_cpu_start, ca.actual_cpu_end);
        free(ring);
        return 1;
    }

    uint64_t ring_dropped = bb_ring_dropped(ring);
    uint64_t permanently_lost = stress_count - ca.delivered;
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_acquire);
    assert_ring_empty_and_consistent(ring, stress_count, pa.enqueued, ca.delivered,
                                     pa.push_retries, "stress_cross_core");
    if (ca.seq_errors != 0ULL || ca.crc_errors != 0ULL) {
        fprintf(stderr, "FAIL: seq_errors=%llu crc_errors=%llu\n",
                (unsigned long long)ca.seq_errors, (unsigned long long)ca.crc_errors);
        free(ring);
        return 1;
    }

    double secs = (double)dt_ns / 1e9;
    double mevps = ((double)stress_count / secs) / 1e6;
    printf("PASS: test_shm_ring "
           "(ncpus=%ld affinity_verified=true prod_cpu=%d->%d cons_cpu=%d->%d "
           "attempts=%llu enqueued=%llu failed_retries=%llu ring_dropped=%llu "
           "delivered=%llu permanently_lost=%llu seq_err=%llu crc_err=%llu "
           "head=%llu tail=%llu remaining=%llu elapsed=%.3fs rate=%.2fMev/s)\n",
           ncpus,
           pa.actual_cpu_start, pa.actual_cpu_end,
           ca.actual_cpu_start, ca.actual_cpu_end,
           (unsigned long long)pa.enqueue_attempts,
           (unsigned long long)pa.enqueued,
           (unsigned long long)pa.push_retries,
           (unsigned long long)ring_dropped,
           (unsigned long long)ca.delivered,
           (unsigned long long)permanently_lost,
           (unsigned long long)ca.seq_errors,
           (unsigned long long)ca.crc_errors,
           (unsigned long long)head,
           (unsigned long long)tail,
           (unsigned long long)(head - tail),
           secs, mevps);
    free(ring);
    return 0;
}
