#include "shm_ring.h"

#include <errno.h>
#include <fcntl.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

static uint64_t realtime_ns_nonzero(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        return 1ULL;
    }
    uint64_t ns = (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
    return (ns == 0ULL) ? 1ULL : ns;
}

static uint64_t new_instance_id(void) {
    uint64_t id = 0ULL;
    /* GRND_NONBLOCK: a producer started early in boot must not wait for entropy. */
    if (getrandom(&id, sizeof(id), GRND_NONBLOCK) != (ssize_t)sizeof(id)) {
        struct timespec ts = { 0 };
        clock_gettime(CLOCK_MONOTONIC, &ts);
        id = ((uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec) ^ (uint64_t)getpid();
    }
    return (id == 0ULL) ? 1ULL : id;
}

void bb_ring_init_local(bb_shm_ring_t *ring, uint64_t epoch) {
    /* Zero everything while magic is still 0 (not yet published). */
    memset(ring, 0, sizeof(*ring));
    ring->version = BB_RING_VERSION;
    ring->capacity = BB_RING_CAPACITY;
    ring->record_size = BB_RECORD_SIZE;
    ring->ring_epoch = (epoch != 0ULL) ? epoch : realtime_ns_nonzero();
    atomic_init(&ring->producer_done, 0u);
    atomic_init(&ring->stop_requested, 0u);
    atomic_init(&ring->instance_id, new_instance_id());
    atomic_init(&ring->head, 0ULL);
    atomic_init(&ring->tail, 0ULL);
    atomic_init(&ring->dropped, 0ULL);
    /* Publish magic LAST with release ordering so consumers see initialized metadata. */
    atomic_store_explicit(&ring->magic, BB_RING_MAGIC, memory_order_release);
}

bool bb_ring_is_valid(const bb_shm_ring_t *ring) {
    if (ring == NULL) {
        return false;
    }
    uint64_t m = atomic_load_explicit(&ring->magic, memory_order_acquire);
    if (m != BB_RING_MAGIC) {
        return false;
    }
    return ring->version == BB_RING_VERSION &&
           ring->capacity == BB_RING_CAPACITY &&
           ring->record_size == BB_RECORD_SIZE;
}

bb_shm_ring_t *bb_ring_create(const char *shm_name, uint64_t epoch) {
    if (shm_name == NULL || shm_name[0] != '/') {
        errno = EINVAL;
        return NULL;
    }

    if (shm_unlink(shm_name) != 0 && errno != ENOENT) {
        return NULL;
    }

    int fd = shm_open(shm_name, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0) {
        return NULL;
    }

    if (ftruncate(fd, (off_t)sizeof(bb_shm_ring_t)) != 0) {
        int saved = errno;
        close(fd);
        shm_unlink(shm_name);
        errno = saved;
        return NULL;
    }

    void *addr = mmap(NULL, sizeof(bb_shm_ring_t), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    int saved = errno;
    close(fd);
    if (addr == MAP_FAILED) {
        shm_unlink(shm_name);
        errno = saved;
        return NULL;
    }

    if (((uintptr_t)addr % _Alignof(bb_shm_ring_t)) != 0u) {
        munmap(addr, sizeof(bb_shm_ring_t));
        shm_unlink(shm_name);
        errno = EFAULT;
        return NULL;
    }

    bb_shm_ring_t *ring = (bb_shm_ring_t *)addr;
    bb_ring_init_local(ring, epoch);
    return ring;
}

bb_shm_ring_t *bb_ring_open(const char *shm_name) {
    if (shm_name == NULL || shm_name[0] != '/') {
        errno = EINVAL;
        return NULL;
    }

    int fd = shm_open(shm_name, O_RDWR, 0);
    if (fd < 0) {
        return NULL;
    }

    struct stat st;
    if (fstat(fd, &st) != 0) {
        int saved = errno;
        close(fd);
        errno = saved;
        return NULL;
    }

    if ((size_t)st.st_size != sizeof(bb_shm_ring_t)) {
        close(fd);
        errno = EAGAIN; /* Producer may still be ftruncating */
        return NULL;
    }

    void *addr = mmap(NULL, sizeof(bb_shm_ring_t), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    int saved = errno;
    close(fd);
    if (addr == MAP_FAILED) {
        errno = saved;
        return NULL;
    }

    if (((uintptr_t)addr % _Alignof(bb_shm_ring_t)) != 0u) {
        munmap(addr, sizeof(bb_shm_ring_t));
        errno = EFAULT;
        return NULL;
    }

    bb_shm_ring_t *ring = (bb_shm_ring_t *)addr;
    if (!bb_ring_is_valid(ring)) {
        munmap(addr, sizeof(bb_shm_ring_t));
        errno = EAGAIN; /* Magic not yet release-stored or version mismatch */
        return NULL;
    }

    return ring;
}

void bb_ring_close(bb_shm_ring_t *ring, const char *unlink_name) {
    if (ring != NULL) {
        munmap(ring, sizeof(bb_shm_ring_t));
    }
    if (unlink_name != NULL) {
        shm_unlink(unlink_name);
    }
}

bool bb_ring_push(bb_shm_ring_t *ring, const bb_record_t *rec) {
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_relaxed);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_acquire);

    if ((head - tail) >= BB_RING_CAPACITY) {
        atomic_fetch_add_explicit(&ring->dropped, 1ULL, memory_order_relaxed);
        return false;
    }

    ring->slots[head & BB_RING_MASK] = *rec;
    atomic_store_explicit(&ring->head, head + 1ULL, memory_order_release);
    return true;
}

size_t bb_ring_peek_batch_offset(const bb_shm_ring_t *ring,
                                 size_t skip_offset,
                                 bb_record_t *out,
                                 size_t max_count) {
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);
    uint64_t avail = head - tail;

    if ((uint64_t)skip_offset >= avail || max_count == 0u) {
        return 0u;
    }
    avail -= (uint64_t)skip_offset;
    if (avail > (uint64_t)max_count) {
        avail = (uint64_t)max_count;
    }

    size_t n = (size_t)avail;
    uint64_t base = tail + (uint64_t)skip_offset;
    for (size_t i = 0; i < n; i++) {
        out[i] = ring->slots[(base + (uint64_t)i) & BB_RING_MASK];
    }
    return n;
}

size_t bb_ring_peek_batch(const bb_shm_ring_t *ring, bb_record_t *out, size_t max_count) {
    return bb_ring_peek_batch_offset(ring, 0u, out, max_count);
}

void bb_ring_commit_tail(bb_shm_ring_t *ring, size_t count) {
    if (count == 0u) {
        return;
    }
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
    atomic_store_explicit(&ring->tail, tail + (uint64_t)count, memory_order_release);
}

bool bb_ring_pop(bb_shm_ring_t *ring, bb_record_t *out) {
    if (bb_ring_peek_batch(ring, out, 1u) == 0u) {
        return false;
    }
    bb_ring_commit_tail(ring, 1u);
    return true;
}
