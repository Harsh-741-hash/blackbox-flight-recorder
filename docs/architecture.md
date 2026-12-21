# Architecture

Navigation: [README](../README.md) · [Design Decisions](design-decisions.md) · [WAL Format](format.md) · [Technical FAQ](technical-faq.md) · [Benchmark CSV](../results/eval_summary_v2.csv)

Two processes share a ring in shared memory. The producer fills it and the writer drains it to log files.

```mermaid
flowchart LR
    P["bb_producer<br/>creates records"] -->|"push"| R["Shared-memory ring<br/>65,536 slots of 64 B"]
    R -->|"read a batch"| W["bb_writer<br/>syncs to WAL"]
    W -->|"append"| D["WAL segments<br/>bb_seg_000001.wal ..."]
    W -.->|"last synced number"| O["Oracle file<br/>F6 tests only"]
    D -->|"scan"| V["bb_recover<br/>checks and repairs"]
```

The producer removes any old ring and creates a new one, `/bb_ring` by default. It stamps each record with `CLOCK_MONOTONIC`. The writer appends to one segment at a time, up to the size set by `--seg-bytes`. For the F6 tests the oracle file is on a separate filesystem, so they can compare it with what survived.

## Processes

| Process | Role | Usual core | Privileges |
|---|---|---|---|
| `bb_producer` | Creates 64 B records at `--rate`, adds a timestamp and a CRC-32C, and puts them in the ring. | Core 0 | Unprivileged |
| `bb_writer` | Moves records from the ring to log segments. Syncs each segment before starting the next and deletes old ones past the retention limit. Can also write `synced_seq=<N>` to an oracle file. | Core 1 | Unprivileged |
| `bb_naive_writer` | A weak baseline for E1, F1 and F6. It uses `fwrite` and `fflush`. It never syncs, checks no CRC, adds no padding and does not seal a segment before the next one. | Core 1 | Unprivileged |
| `bb_recover` | Checks headers, CRCs, segment order, epochs, duplicates and gaps. The writer runs the same code from `src/recover_core.c` at startup. | Any | Unprivileged |

## The shared-memory ring

`include/shm_ring.h` defines the ring. The producer and writer update different counters, and each counter has its own 64-byte cache line. That stops the two cores from slowing each other down.

| Offset | Size | Field | Writer | Ordering |
|---:|---:|---|---|---|
| `0` | `8` | `magic` (`0x424253484D303031`) | Producer (stored last on init) | `release` store / `acquire` load |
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

The build fails if the 64-bit atomics are not lock-free (`ATOMIC_LLONG_LOCK_FREE == 2`), if the ring is not aligned to 64 bytes, if an offset moves, or if the capacity of 65536 stops being a power of two.

## How one record moves from the producer to disk

A slot can be free for reuse while its record still waits for a sync.

1. The producer creates a record with the next `seq` and offers it to the ring.
2. `bb_ring_push()` copies the record into a slot, then publishes `head + 1` with a release store. If the ring is full, `dropped` goes up and that record is gone.
3. The writer reads the record with `bb_ring_peek_batch_offset()`. The slot stays in use.
4. In `odirect` mode the writer copies the record into an aligned 4096 B buffer, `blk_buf`. The original stays in the ring, and `staged_count` tells the next read how many to skip.
5. `write()` returns. In buffered modes the bytes are now in the page cache. In `odirect` mode a 4096 B block went around the page cache.
6. `bb_ring_commit_tail()` advances `tail`. In buffered modes the slot can be reused before the data is synced. The table below shows when each mode releases it.
7. `fdatasync()` returns 0.
8. The writer adds the record to `committed_records` and stores its latency in `commit_hist`. With `--oracle` it also appends `synced_seq=<N>` to the oracle file.
9. After a crash, `bb_recover` reads the segment and checks the header, magic, event type and CRC-32C.

Recovery checks the first telemetry sequence of every epoch. With `prev_last_seq = 0` it expects sequence 1. If retention removed an earlier segment, the surviving header supplies the baseline. Use `--continue-seq` with the same epoch and its existing history. The writer can stay up during such a restart. It sees the new ring's instance ID, drains the old ring and carries the last sequence forward. If the log starts at a later sequence with no history, recovery cannot tell that from missing records.

### What each mode does

The writer releases ring slots and counts durable records at different points.

| Mode | Sync call | When `tail` advances | When the durable counters and oracle advance | What can be unsynced |
|---|---|---|---|---|
| `none` | None during append; `fdatasync()` on segment seal only | After `write()` completes | Right after `write()`, so they do not mean the data is on disk | Everything since the last seal or OS writeback |
| `fdatasync-batch` | `fdatasync()` every `--sync-ms` | After `write()` completes and any sync due on this append succeeds | After `fdatasync()` succeeds | About `--sync-ms` of data. It can be more if the writer is delayed, the card stalls or a sync fails. |
| `fsync-every` | `fdatasync()` after every batch, despite the name | After `write()` + `fdatasync()` complete | After `fdatasync()` succeeds | The batch being written |
| `odirect` | `4096 B` aligned `O_DIRECT` `write()` + `fdatasync()` | After both `write()` and `fdatasync()` succeed | After `fdatasync()` succeeds | The block being filled. Its records stay in the ring until the sync succeeds, so a restarted writer can replay them if the ring survives. |
| `naive` | None (`fwrite()` + `fflush()` only) | After `fwrite()` + `fflush()` | After `fflush()`, with no sync | Everything |

If the machine loses power, the ring is gone and only data already on the card can be recovered. Killing the process with `SIGKILL` is a milder test because the page cache survives.

## Restarting the producer

```mermaid
sequenceDiagram
    participant P1 as Producer (epoch E1)
    participant SHM as /bb_ring
    participant W as bb_writer
    participant WAL as WAL Directory

    P1->>SHM: Create ring (epoch=E1), push seq 1..N
    W->>SHM: Read records
    W->>WAL: bb_seg_000001.wal (epoch=E1)
    P1->>SHM: producer_done = 1 (release)
    W->>WAL: Drain the rest, sync and close segment 1
    Note over SHM: New producer restarts
    P1->>SHM: Replace the ring (epoch=E2)
    W->>SHM: Detect new epoch or instance_id
    W->>WAL: Create bb_seg_000002.wal, sync the directory
```

- The writer only asks whether the epoch changed. It never asks which epoch is larger, because the clock can jump on a board without a battery-backed RTC. A changed `instance_id` also means a new ring, even if the epoch is the same.
- Segments are ordered by `segment_id` (1, 2, 3, ...). Timestamps play no part.
- `prev_last_seq` holds the last telemetry sequence of the previous segment. It resets to 0 when the epoch changes.

## Rotating and deleting segments

The code is in `src/wal_io.c`, in `bb_wal_writer_seal_current` and `bb_wal_writer_open_next_seg`. The writer does this in order:

1. Flush pending records. In `odirect` mode, fill a partial 4096 B block with `PAD` records, then write and sync it.
2. Sync segment N in every mode, `none` included, and record the time in `seal_hist`.
3. Update the counters and latency histogram in `account_file_sync()`. If this sync covered new telemetry (`pending_sync_seq != 0`), delete any old segments that are due.
4. Append `synced_seq=<N>` to the oracle file if there is one. `none` mode skips this step.
5. Close segment N.
6. Create segment N+1 with `O_CREAT | O_EXCL`, so an existing file is never overwritten.
7. Sync the directory, so the new file name survives a power cut.
8. Write the 64 B header. In `odirect` mode it waits in `blk_buf` and goes out with the first block.
9. Mark old segments for deletion if `max_segments` is set (`max_segments != 0`). The writer deletes them once the new segment holds synced telemetry. Segments with only a header or `PAD` records go first, then the oldest telemetry. Then it syncs the directory again.

## What the writer does at startup

The writer cannot know whether the last shutdown was clean. Before it writes anything new, it does the following:

1. Scans the directory in crash-tolerant mode without changing it. If valid records follow a damaged nonzero slot in the final segment, the writer exits 3. Pass `--accept-discard` to repair anyway. The example systemd unit does not restart the writer after exit 3.
2. Copies any unusable tail of the final segment to `bb_seg_<id>.wal.discarded`, cuts it off, and syncs the file and the directory. It prints the discarded counts and the backup path to stderr.
3. Removes a 0-byte final segment and keeps its `.wal.discarded` file. An empty file in the middle of the log would count as corruption.
4. Checks that the repaired log passes strict recovery with exit code 0 or 2. Code 3 stops the writer.
5. Syncs the last surviving segment and the directory, then creates `segment_id + 1`.
