# Architecture

Navigation: [README](../README.md) · [Design Decisions](design-decisions.md) · [WAL Format](format.md) · [Technical FAQ](technical-faq.md) · [Benchmark CSV](../results/eval_summary.csv)

This document describes the runtime architecture, process boundaries, memory ordering, durability policies, exact segment-rotation sequence, SHM acknowledgement semantics, and crash-recovery lifecycle of **blackbox-flight-recorder**.

## High-Level Data Flow

```mermaid
flowchart LR
    P["bb_producer (C11)\nCore 0 | CLOCK_MONOTONIC\nshm_unlink + O_CREAT|O_EXCL"] -->|"lock-free SPSC push\n(acquire/release)"| R["POSIX SHM Ring\n--name /bb_ring\n65,536 x 64 B (4 MiB)\ncache-line padded"]
    R -->|"peek batch\n(tail advances per mode)"| W["bb_writer (C11)\nCore 1 | --seg-bytes\nnone | fdatasync-batch |\nfsync-every | odirect"]
    W -->|"fdatasync(seg_N), close,\nO_CREAT|O_EXCL seg N+1, fsync(dir_fd)"| D["Segmented WAL\nbb_seg_000001.wal ...\n64 B hdr + 64 B records"]
    W -.->|"F6 optional oracle:\nsynced_seq=N"| O["Sidecar Oracle\n(separate filesystem)"]
    D -->|"STRICT (sealed)\nor --crash-tolerant (last)"| V["bb_recover (C11)\nrecover_core.c\nJSON + --dump-last"]
```

## Process Boundaries

| Process | Role | Typical Pinning | Privileges |
|---|---|---|---|
| `bb_producer` | Generates fixed 64 B telemetry records at `--rate`, stamps `CLOCK_MONOTONIC` ns, computes CRC-32C, and publishes into the SHM ring. | Core 0 | Unprivileged |
| `bb_writer` | Attaches to the SHM ring, drains records into append-only WAL segments using the selected durability mode, enforces seal-before-rotate and segment retention, and optionally emits `synced_seq=<N>` to an external oracle file. | Core 1 | Unprivileged |
| `bb_naive_writer` | Deliberately weak reference baseline (`fwrite` + `fflush`, no CRC checking, no `fdatasync`, no `PAD`, no seal-before-rotate). Used for E1/F1/F6 comparison only. | Core 1 | Unprivileged |
| `bb_recover` | Offline/startup recovery CLI wrapping the pure scanner in `src/recover_core.c`. Validates headers, record CRCs, segment identity, epoch transitions, duplicates, and sequence gaps. | Any | Unprivileged |

## Shared-Memory SPSC Ring (`include/shm_ring.h`)

The ring is mapped with `shm_open()` + `ftruncate()` + `mmap(MAP_SHARED)`. Producer-written and consumer-written hot fields are isolated on separate 64-byte cache lines:

| Offset | Size | Field | Writer | Ordering |
|---:|---:|---|---|---|
| `0` | `8` | `magic` (`0x424253484D303031`) | Producer (stored **last** on init) | `release` store / `acquire` load |
| `8` | `4` | `version` (`2`) | Producer (init) | Ordered by `magic` |
| `12` | `4` | `capacity` (`65536`) | Producer (init) | Ordered by `magic` |
| `16` | `4` | `record_size` (`64`) | Producer (init) | Ordered by `magic` |
| `20` | `4` | `producer_done` | Producer | `release` store / `acquire` load |
| `24` | `8` | `ring_epoch` | Producer (init) | Ordered by `magic` |
| `32` | `4` | `stop_requested` | Writer | `release` store / `acquire` load |
| `40` | `8` | `instance_id` | Producer (init, random per ring) | Ordered by `magic` |
| `64` | `8` | `head` | Producer only | `release` store / `acquire` load |
| `128` | `8` | `tail` | Consumer only | `release` store / `acquire` load |
| `192` | `8` | `dropped` | Producer only | `relaxed` |
| `256` | `4 MiB` | `slots[65536]` | Producer writes slot; consumer reads slot | Synchronized via `head` and `tail` |

Compile-time `_Static_assert`s enforce `ATOMIC_LLONG_LOCK_FREE == 2`, `_Alignof(bb_shm_ring_t) == 64`, exact cache-line offsets, and power-of-two capacity (`65536`).

## From capture to recovery

A slot can be free for reuse while its record still waits for a storage sync. Follow one event from the producer to the recovery scan.

1. **Offered:** Producer generates a record with monotonic `seq` and attempts to enqueue it.
2. **Enqueued:** `bb_ring_push()` writes `slots[head & mask]` and release-stores `head + 1`. (If full, `dropped` increments and the event is lost permanently.)
3. **Observed in SHM:** `bb_writer` peeks the record via `bb_ring_peek_batch_offset()` without advancing `tail`.
4. **Staged (userspace):** In `odirect` mode, the record is copied into the aligned 4096 B `blk_buf` while remaining unacked in SHM (`skip = writer.staged_count`).
5. **`write()` completed:** Kernel accepted the bytes (`write()` returned full length). For buffered modes this places bytes in the OS page cache; for `odirect` it submits an aligned 4096 B block bypassing the page cache.
6. **SHM `tail` advanced:** `bb_ring_commit_tail()` release-stores `tail + ack`. **This does not universally imply `fdatasync()` has completed** (see table below).
7. **`fdatasync()` completed:** `bb_fdatasync_retry(seg_fd)` returned `0`.
8. **Durable acknowledgement recorded:** `committed_records` advances, `commit_hist` records latency, and (if `--oracle` is set) `synced_seq=<N>` is appended to the sidecar file.
9. **Recovered:** `bb_recover` reads the WAL segment after restart/fault and validates header, magic, event type, and CRC-32C.

Recovery checks the first telemetry sequence of every epoch. With `prev_last_seq = 0` it expects sequence 1. If retention removed an earlier segment, the surviving header supplies the baseline. Use `--continue-seq` with the same epoch and its existing history. The writer can stay up during such a restart. It sees the new ring's instance ID, drains the old ring and carries the last sequence forward. A nonzero starting offset with no history is indistinguishable from a missing prefix.

### Per-Mode Acknowledgement & Durability Matrix

The writer releases ring slots and counts durable records at different points.

| Mode | Underlying Sync Syscall | When SHM `tail` Advances | When Durable Counters / Oracle Advance | Buffered Unsynced Window |
|---|---|---|---|---|
| `none` | None during append; `fdatasync()` on segment seal only | After `write()` completes | Immediately after `write()` (records **write-return** only, not power-loss durable) | Unbounded until seal/OS writeback |
| `fdatasync-batch` | Periodic `fdatasync()` (`bb_fdatasync_retry`) every `--sync-ms` | After `write()` completes and any sync due on this append succeeds | After `fdatasync()` succeeds | Nominal synchronization interval of `--sync-ms`. Actual unsynchronized exposure may be longer during scheduling delays, I/O stalls, or synchronization failures. |
| `fsync-every` *(CLI name)* | **`fdatasync()` (`bb_fdatasync_retry`) after every submitted batch** (not `fsync()`) | After `write()` + `fdatasync()` complete | After `fdatasync()` succeeds | Current in-flight batch only |
| `odirect` | `4096 B` aligned `O_DIRECT` `write()` + `fdatasync()` | **Only after** both `write()` and `fdatasync()` succeed | After `fdatasync()` succeeds | Staged records remain unacknowledged in SHM until the aligned write and required `fdatasync()` complete successfully. Replay depends on the SHM mapping surviving. |
| `naive` *(baseline)* | None (`fwrite()` + `fflush()` only) | After `fwrite()` + `fflush()` | Records `fflush()`-return only; no CRC, no seal | Unbounded |

*Note on OS power loss:* If the entire machine loses power, the volatile POSIX SHM ring disappears. Only data actually persisted to non-volatile storage before power loss can be recovered. Process-kill (`SIGKILL`) tests do not lose the OS page cache.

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
    W->>WAL: Drain remaining, fdatasync(seg_1), close
    Note over SHM: New producer restarts
    P1->>SHM: shm_unlink + O_CREAT|O_EXCL (epoch=E2)
    W->>SHM: Detect new epoch or instance_id
    W->>WAL: O_CREAT|O_EXCL bb_seg_000002.wal, fsync(dir_fd)
```

- Epochs are compared strictly for **inequality** (`ring_epoch != current_epoch`), because `CLOCK_REALTIME` can step on hardware without a battery-backed RTC. A changed `instance_id` also means a new ring, even if the epoch is the same.
- Segments are ordered strictly by monotonic `segment_id` (`1, 2, 3, ...`), never by wall-clock timestamps.
- `prev_last_seq` carries forward the last non-`PAD` sequence number only within the same epoch; across an epoch change it resets to `0`.

## Exact Segment Rotation & Retention Sequence (`src/wal_io.c`)

Normal rotation (`bb_wal_writer_open_next_seg` + `bb_wal_writer_seal_current`):

1. Flush pending records (in `odirect`, pad any partial 4096 B block with `BB_EVT_PAD` and call `write()` + `fdatasync()`).
2. Call `bb_fdatasync_retry(seg_N_fd)` — **even in `none` mode** — and record elapsed time in `seal_hist`.
3. Call `account_file_sync()` (updates `synced_records`, `committed_records` for non-`none` modes, `commit_hist`, and pending retention if `pending_sync_seq != 0`).
4. For non-`none` modes, append `synced_seq=<N>` to the oracle sidecar if configured.
5. Close `seg_N_fd`.
6. Create `bb_seg_(N+1).wal` exclusively (`O_CREAT | O_EXCL | O_WRONLY`, plus `O_DIRECT` in `odirect` mode).
7. Call `bb_fsync_retry(dir_fd)` immediately after creation so the new directory entry is durable.
8. Header handling: in `odirect` mode, stage the 64 B header in `blk_buf` (written once with first records or `PAD` on seal); in buffered modes, write the 64 B header immediately via `bb_write_all()`.
9. Set `retention_pending = (max_segments != 0)`. Old segments are evicted **only after** the new segment contains successfully synced telemetry (`pending_sync_seq != 0`): empty header-only or `PAD`-only segments are unlinked first, then the oldest excess telemetry segments, followed by `bb_fsync_retry(dir_fd)`.

## Startup Recovery Lifecycle (Differs from Normal Rotation)

On startup, `bb_writer` cannot know whether the prior shutdown was clean, so it:
1. Scans the directory in crash-tolerant mode without changing it. If valid records follow a damaged nonzero slot in the final segment, the writer exits 3. Pass `--accept-discard` to repair anyway.
2. Copies any discarded tail bytes from the final segment to `bb_seg_<id>.wal.discarded`, truncates to `repair_offset`, calls `fdatasync(seg_fd)`, and calls `fsync(dir_fd)`. It prints the discarded counts and the backup path to stderr.
3. Removes a trailing `0`-byte final segment (preserving any `.wal.discarded` evidence) so it can never become a corrupt non-final segment.
4. Calls `bb_seal_existing_last_segment()` (`fdatasync(seg_fd)` + `close()` + `fsync(dir_fd)`) on the surviving previous segment before creating `segment_id + 1`.
5. Verifies the repaired directory passes `STRICT` rules (`exit 0` or `2`, never `3`) before accepting new writes.
