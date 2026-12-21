#ifndef BB_SHM_RING_H
#define BB_SHM_RING_H

#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "wal_format.h"

_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "64-bit atomics must be always lock-free for SHM");
_Static_assert(sizeof(unsigned long long) == 8, "unsigned long long must be 64 bits");

#define BB_RING_MAGIC        0x424253484D303031ULL
#define BB_RING_VERSION      2u
#define BB_RING_DEFAULT_NAME "/bb_ring"
#define BB_RING_CAPACITY     65536u /* 65,536 * 64 B = 4 MiB */
#define BB_RING_MASK         (BB_RING_CAPACITY - 1u)

typedef struct {
    _Atomic uint64_t magic;                           /* 0..7   stored last on init */
    uint32_t version;                                 /* 8..11  BB_RING_VERSION */
    uint32_t capacity;                                /* 12..15 BB_RING_CAPACITY */
    uint32_t record_size;                             /* 16..19 64 bytes */
    _Atomic uint32_t producer_done;                   /* 20..23 1 when producer stops cleanly */
    uint64_t ring_epoch;                              /* 24..31 session ID (inequality check only) */
    _Atomic uint32_t stop_requested;                  /* 32..35 writer -> producer */
    _Atomic uint64_t instance_id;                     /* 40..47 random per ring creation, nonzero */
    _Alignas(64) _Atomic uint64_t head;               /* 64     written by producer only */
    _Alignas(64) _Atomic uint64_t tail;               /* 128    written by consumer only */
    _Alignas(64) _Atomic uint64_t dropped;            /* 192    incremented when ring is full */
    _Alignas(64) bb_record_t slots[BB_RING_CAPACITY]; /* 256+ */
} bb_shm_ring_t;

_Static_assert(offsetof(bb_shm_ring_t, magic) == 0, "ring magic offset");
_Static_assert(offsetof(bb_shm_ring_t, version) == 8, "ring version offset");
_Static_assert(offsetof(bb_shm_ring_t, capacity) == 12, "ring capacity offset");
_Static_assert(offsetof(bb_shm_ring_t, record_size) == 16, "ring record_size offset");
_Static_assert(offsetof(bb_shm_ring_t, producer_done) == 20, "ring producer_done offset");
_Static_assert(offsetof(bb_shm_ring_t, ring_epoch) == 24, "ring ring_epoch offset");
_Static_assert(offsetof(bb_shm_ring_t, stop_requested) == 32, "stop request offset");
_Static_assert(offsetof(bb_shm_ring_t, instance_id) == 40, "ring instance_id offset");
_Static_assert(offsetof(bb_shm_ring_t, head) == 64, "ring head cache-line offset");
_Static_assert(offsetof(bb_shm_ring_t, tail) == 128, "ring tail cache-line offset");
_Static_assert(offsetof(bb_shm_ring_t, dropped) == 192, "ring dropped cache-line offset");
_Static_assert(offsetof(bb_shm_ring_t, slots) == 256, "ring slots cache-line offset");
_Static_assert(_Alignof(bb_shm_ring_t) == 64, "ring struct alignment must be 64 bytes");
_Static_assert((BB_RING_CAPACITY & BB_RING_MASK) == 0u, "capacity must be power of 2");

/* Initialize a ring in memory the caller owns. Stores magic last, so a reader that
 * sees it also sees the other fields. If epoch == 0, takes one from CLOCK_REALTIME. */
void bb_ring_init_local(bb_shm_ring_t *ring, uint64_t epoch);

/* Producer: remove any old ring with this name and create a new one.
 * Returns the mapped ring, or NULL with errno set. */
bb_shm_ring_t *bb_ring_create(const char *shm_name, uint64_t epoch);

/* Consumer: map an existing ring and check its header. Returns NULL with errno set
 * on error. EAGAIN means the ring is not ready yet or has another version. */
bb_shm_ring_t *bb_ring_open(const char *shm_name);

/* Unmap the ring. Also remove its name if unlink_name is given. */
void bb_ring_close(bb_shm_ring_t *ring, const char *unlink_name);

bool bb_ring_is_valid(const bb_shm_ring_t *ring);

/* Producer only. Returns false and raises dropped if the ring is full. */
bool bb_ring_push(bb_shm_ring_t *ring, const bb_record_t *rec);

/* Consumer only. Copies up to max_count records, starting skip_offset past tail.
 * tail does not move, so a restarted writer can read them again. Returns the count. */
size_t bb_ring_peek_batch_offset(const bb_shm_ring_t *ring,
                                 size_t skip_offset,
                                 bb_record_t *out,
                                 size_t max_count);

/* The same with skip_offset = 0. */
size_t bb_ring_peek_batch(const bb_shm_ring_t *ring, bb_record_t *out, size_t max_count);

/* Consumer only. Frees count slots. Call it after the records are written. */
void bb_ring_commit_tail(bb_shm_ring_t *ring, size_t count);

/* Peek and commit one record. Returns false if the ring is empty. */
bool bb_ring_pop(bb_shm_ring_t *ring, bb_record_t *out);

/* Compare for change, not order: CLOCK_REALTIME can jump on a board without an RTC. */
static inline bool bb_ring_epoch_changed(const bb_shm_ring_t *ring, uint64_t current_epoch) {
    return ring->ring_epoch != current_epoch;
}

static inline uint64_t bb_ring_instance(const bb_shm_ring_t *ring) {
    return atomic_load_explicit(&ring->instance_id, memory_order_relaxed);
}

/* A producer restarted with the same epoch still creates a new ring instance. */
static inline bool bb_ring_replaced(const bb_shm_ring_t *ring, uint64_t epoch, uint64_t instance) {
    return bb_ring_epoch_changed(ring, epoch) || bb_ring_instance(ring) != instance;
}

/* The request applies only to this mapping. Only the producer publishes done. */
static inline void bb_ring_request_stop(bb_shm_ring_t *ring) {
    atomic_store_explicit(&ring->stop_requested, 1u, memory_order_release);
}

static inline bool bb_ring_stop_requested(const bb_shm_ring_t *ring) {
    return atomic_load_explicit(&ring->stop_requested, memory_order_acquire) != 0u;
}

static inline void bb_ring_mark_done(bb_shm_ring_t *ring) {
    atomic_store_explicit(&ring->producer_done, 1u, memory_order_release);
}

static inline bool bb_ring_is_done(const bb_shm_ring_t *ring) {
    return atomic_load_explicit(&ring->producer_done, memory_order_acquire) != 0u;
}

static inline uint64_t bb_ring_dropped(const bb_shm_ring_t *ring) {
    return atomic_load_explicit(&ring->dropped, memory_order_relaxed);
}

static inline uint64_t bb_ring_size_approx(const bb_shm_ring_t *ring) {
    uint64_t h = atomic_load_explicit(&ring->head, memory_order_acquire);
    uint64_t t = atomic_load_explicit(&ring->tail, memory_order_acquire);
    return (h >= t) ? (h - t) : 0u;
}

#endif /* BB_SHM_RING_H */
