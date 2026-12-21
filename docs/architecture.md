# Architecture

This document describes the runtime architecture, process boundaries, memory ordering, durability policies, and crash-recovery lifecycle of **blackbox-flight-recorder**.

## High-Level Data Flow

```mermaid
flowchart LR
    P["bb_producer (C11)\nCore 0 | CLOCK_MONOTONIC\nshm_unlink + O_CREAT|O_EXCL"] -->|"lock-free SPSC push\n(acquire/release)"| R["POSIX SHM Ring\n--name /bb_ring\n65,536 x 64 B (4 MiB)\ncache-line padded"]
    R -->|"peek batch\n(tail advances post-write)"| W["bb_writer (C11)\nCore 1 | --seg-bytes\nnone | fdatasync-batch |\nfsync-every | odirect"]
    W -->|"fdatasync(seg_N) +\nfsync(dir_fd) before seg N+1"| D["Segmented WAL\nbb_seg_000001.wal ...\n64 B hdr + 64 B records"]
    W -.->|"F6 optional oracle:\nsynced_seq=N"| O["Sidecar Oracle\n(separate filesystem)"]
    D -->|"STRICT (sealed)\nor --crash-tolerant (last)"| V["bb_recover (C11)\nrecover_core.c\nJSON + --dump-last"]
```

## Process Boundaries

| Process | Role | Typical Pinning | Privileges |
|---|---|---|---|
| `bb_producer` | Generates fixed 64 B telemetry records at a configured rate (`--rate`), stamps `CLOCK_MONOTONIC` ns, computes CRC-32C, and publishes into the SHM ring. | Core 0 | Unprivileged |
| `bb_writer` | Attaches to the SHM ring, drains records into append-only WAL segments according to the selected durability mode, enforces seal-before-rotate and segment retention, and optionally emits `synced_seq=<N>` to an external oracle file. | Core 1 | Unprivileged |
| `bb_naive_writer` | Deliberately weak reference baseline (`fwrite` + `fflush`, no CRC checking, no `fdatasync`, no `PAD`, no seal-before-rotate). Used for E1/F1/F6 comparison only. | Core 1 | Unprivileged |
| `bb_recover` | Offline/startup recovery CLI wrapping the pure scanner in `src/recover_core.c`. Validates headers, record CRCs, segment identity, epoch transitions, duplicates, and sequence gaps. | Any | Unprivileged |

## Shared-Memory SPSC Ring (`include/shm_ring.h`)

The ring is mapped with `shm_open()` + `ftruncate()` + `mmap(MAP_SHARED)`. Every producer-written and consumer-written hot field is isolated on its own 64-byte cache line to avoid false sharing:

| Offset | Size | Field | Writer | Ordering |
|---:|---:|---|---|---|
| `0` | `8` | `magic` (`0x424253484D303031`) | Producer (stored **last** on init) | `release` store / `acquire` load |
| `8` | `4` | `version` (`1`) | Producer (init) | Ordered by `magic` |
| `12` | `4` | `capacity` (`65536`) | Producer (init) | Ordered by `magic` |
| `16` | `4` | `record_size` (`64`) | Producer (init) | Ordered by `magic` |
| `20` | `4` | `producer_done` | Producer | `release` store / `acquire` load |
| `24` | `8` | `ring_epoch` | Producer (init) | Ordered by `magic` |
| `32` | `4` | `stop_requested` | Writer | `release` store / `acquire` load |
| `64` | `8` | `head` | Producer only | `release` store / `acquire` load |
| `128` | `8` | `tail` | Consumer only | `release` store / `acquire` load |
| `192` | `8` | `dropped` | Producer only | `relaxed` |
| `256` | `4 MiB` | `slots[65536]` | Producer writes slot; consumer reads slot | Synchronized via `head` and `tail` |

Compile-time `_Static_assert`s enforce:
- `ATOMIC_LLONG_LOCK_FREE == 2` (64-bit atomics are always lock-free across processes).
- `_Alignof(bb_shm_ring_t) == 64` and exact offsets for every cache-line-aligned field.
- Power-of-two capacity (`BB_RING_CAPACITY == 65536`).

## Memory Ordering & Ownership

1. **Startup publication:** `bb_producer` executes `shm_unlink` (ignoring `ENOENT`), creates a fresh segment with `O_CREAT | O_EXCL | O_RDWR`, initializes all metadata, and performs a `memory_order_release` store to `magic` **last**. `bb_writer` polls with `memory_order_acquire` on `magic` before reading any header fields.
2. **Producer push (`bb_ring_push`):** Loads `head` (`relaxed`) and `tail` (`acquire`). If `head - tail >= capacity`, increments `dropped` (`relaxed`) and returns `false` without blocking. Otherwise writes `slots[head & mask]` and publishes `head + 1` with `memory_order_release`.
3. **Consumer peek & commit (`bb_ring_peek_batch_offset`, `bb_ring_commit_tail`):** Loads `tail` (`relaxed`) and `head` (`acquire`), copies ready slots into a local buffer without advancing `tail`, writes and synchronizes them to disk, and **only then** publishes `tail + count` with `memory_order_release`.
4. **At-least-once semantics:** If `bb_writer` is killed (`SIGKILL`) after writing a batch to disk but before committing `tail`, a restarted writer re-drains those records. `bb_recover` counts these exact `(epoch, seq)` repeats in `dup_seqs` while reporting unique records in `unique_telemetry_records`.

## Epoch Handoff & Restart Lifecycle

```mermaid
sequenceDiagram
    participant P1 as Producer (epoch E1)
    participant SHM as /bb_ring
    participant W as bb_writer
    participant WAL as WAL Directory

    P1->>SHM: Create ring (epoch=E1), push seq 1..N
    W->>SHM: Peek & write records
    W->>WAL: bb_seg_000001.wal (epoch=E1)
    P1->>SHM: producer_done = 1 (release)
    W->>WAL: Drain remaining, fdatasync(seg_1), fsync(dir_fd)
    Note over SHM: New producer restarts
    P1->>SHM: shm_unlink + O_CREAT|O_EXCL (epoch=E2)
    W->>SHM: Detect ring_epoch != E1 (inequality only)
    W->>WAL: Open bb_seg_000002.wal (epoch=E2, prev_last_seq=0)
```

- Epochs are compared strictly for **inequality** (`ring_epoch != current_epoch`), because `CLOCK_REALTIME` can step on hardware without a battery-backed RTC (such as a stock Raspberry Pi 5).
- Segments are ordered strictly by monotonic `segment_id` (`1, 2, 3, ...`), never by wall-clock timestamps.
- `prev_last_seq` records the last non-`PAD` sequence number of the previous segment **only** within the same epoch; across an epoch change it resets to `0`.

## Durability Modes

| Mode | Syscall / Alignment Strategy | Sync Trigger | Tail Guarantees |
|---|---|---|---|
| `none` | Buffered `write()` only | None (except seal `fdatasync` on rotation) | Survives `SIGKILL` (page cache); loses unsynced data on power loss |
| `fdatasync-batch` | Buffered `write()` + periodic `fdatasync()` | Elapsed `--sync-ms` (e.g., `10 ms` or `100 ms`) or batch threshold | All acknowledged records synced to block layer |
| `fsync-every` | Buffered `write()` + `fsync()` | Every `--batch` records (`64` or `1`) | Strongest metadata + data flush; high write amplification on ext4 |
| `odirect` | `4096 B` aligned `O_DIRECT` + `fdatasync()` | Every partial/full block flush with `BB_EVT_PAD` filler | Bypasses page cache; strictly append-only (no in-place rewrites) |
| `naive` *(baseline)* | `fwrite()` + `fflush()` only | None | Intentionally weak reference; no CRC check, no `fdatasync`, no seal |

## Segment Rotation & Seal-Before-Rotate

Before opening `bb_seg_(N+1).wal`, `bb_writer` enforces:
1. Flush any pending records (filling any partial `O_DIRECT` block with `BB_EVT_PAD` records).
2. Call `fdatasync(seg_N_fd)` — even in `none` mode — so sealed segments are always `STRICT`-safe.
3. Call `fsync(dir_fd)` so the directory entry for segment `N` is durable before segment `N+1` is created.
4. Create `bb_seg_(N+1).wal` exclusively, write its 64-byte header, and call `fsync(dir_fd)`.
5. Apply retention eviction (`--max-segments`, default `16`) only **after** the new segment contains successfully synced telemetry. Empty header-only or `PAD`-only segments are evicted first, followed by the oldest telemetry segment, followed by `fsync(dir_fd)`.

## Writer Startup & Recovery Lifecycle

On startup, `bb_writer` cannot assume the previous shutdown was clean. It therefore:
1. Runs `bb_recover_dir(dir, BB_RECOVER_CRASH_TOLERANT, repair=true)` on the existing WAL directory.
2. Copies any discarded tail bytes from the final segment to `bb_seg_<id>.wal.discarded`, truncates to `repair_offset`, calls `fdatasync(seg_fd)` and `fsync(dir_fd)`.
3. Removes a trailing `0`-byte final segment (preserving any `.wal.discarded` evidence) so it can never become a corrupt non-final segment.
4. Synchronizes the surviving previous segment (`fdatasync` + `fsync(dir_fd)`) before creating `segment_id + 1`.
5. Verifies the repaired directory passes `STRICT` rules (`exit 0` or `2`, never `3`) before accepting new writes.
