# Engineering Interview Q&A (12 Questions)

Concise, technically accurate answers grounded in the actual implementation and measured Pi 5 / CI results.

## 1. How does the lock-free SHM ring avoid data races and false sharing?
It uses a single-producer/single-consumer (SPSC) ring mapped via `shm_open` + `mmap(MAP_SHARED)` with `_Alignas(64)` separating `head`, `tail`, and `dropped` onto distinct cache lines (`offsets 64, 128, 192`). On startup, `bb_producer` writes all metadata first and release-stores `magic` **last**; `bb_writer` acquire-loads `magic`. During streaming, the producer writes the 64-byte slot and release-stores `head + 1`, while the consumer acquire-loads `head`, reads the slot, writes/syncs to disk, and only then release-stores `tail + count`. `_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2)` guarantees lock-free 64-bit atomics across processes.

## 2. Why did you choose CRC-32C over IEEE CRC-32 or SHA-256?
CRC-32C (Castagnoli) offers strong burst-error detection and maps directly to single-cycle ARMv8 instructions (`__crc32cd`). Runtime dispatch via `getauxval(AT_HWCAP)` (`HWCAP_CRC32`) uses hardware on ARM64 and falls back to a slice-by-8 LUT elsewhere. On Raspberry Pi 5 (`E2`, 10M × 64 B in RAM, CPU 0), hardware CRC-32C achieved `4,664.62 MB/s` (`13.72 ns/rec`) versus `1,242.9 MB/s` (`51.49 ns/rec`) in software — a `3.753×` speedup with identical checksum (`0xA0FBA3B4`). SHA-256 defends against malicious tampering, which is outside this corruption-detection threat model and far slower.

## 3. How do `fdatasync-batch`, `fsync-every`, and `O_DIRECT` compare on the Pi 5?
In `E1` (`50,000 ev/s` offered, 3 repeats on microSD ext4):
- `fdatasync-batch (100 ms)` committed `49,944.3 ev/s` with `0` drops, `71.3 ms` p50 commit latency, and `1.071×` block-layer write amplification.
- `fsync-every (batch 64)` dropped to `13,996.8 ev/s` with `883,237` drops, `4.73 s` p50 commit latency, and `8.967×` amplification because every `fsync` flushes ext4 metadata/journal blocks.
- `odirect (10 ms)` dropped to `15,075.3 ev/s` with `850,787` drops and `7.988×` amplification.
- `none` only measures write-return (`48,373.7 ev/s`) and lost `153,640` pre-drop records across 10 `dm-flakey` trials, whereas both `batch100` and `odirect` lost `0`.

## 4. Why use `PAD` records in `O_DIRECT` mode instead of rewriting partial blocks?
`O_DIRECT` requires `4096 B`-aligned writes. Rewriting a previously synced partial 4 KiB block in place (or updating a clean-close flag in block 0) exposes already-committed records to corruption if power fails mid-write. Filling the remaining slots of a partial block with valid-CRC `BB_EVT_PAD` records (`event_type = 5`, `seq = 0`) keeps every segment strictly append-only at a small space cost.

## 5. What is the difference between a torn tail and a zero hole?
A **torn tail** is an all-zero run (or `1..63 B` partial record) reaching EOF of the **final** segment, expected after an abrupt crash or unsynced write. In `STRICT` mode, it returns `exit 2` (`WARN`) and can be truncated with `--repair`. A **zero hole** is an all-zero 64-byte slot followed by non-zero data (or inside any sealed non-final segment); in `STRICT` mode it returns `exit 3` (`CORRUPT`). In `--crash-tolerant` mode on the final segment, scanning stops at the first zero or invalid slot and discards everything after it.

## 6. What does `dm-flakey` actually prove, and what are its limitations?
In `F6` (40 trials on `ubuntu-latest` ext4 via CI run `50705863922`, commit `76b5001`), `dm-flakey` silently dropped writes after a random `t_drop` while `fdatasync`/`fsync` returned `0`. Comparing against a separate-filesystem sidecar oracle showed `0` lost pre-drop records for `batch100` and `odirect`, versus `153,640` lost for `none` and `136,653` lost for `naive`. However, `dm-flakey` operates at the Linux block layer — it does **not** model hardware write reordering, torn 512 B sectors, or a microSD card's volatile internal DRAM cache. It validates sync discipline, not physical microSD power-loss survival.

## 7. Why can block-layer write amplification differ from NAND wear and TBW?
We measure block-layer writes from `/sys/block/mmcblk0/stat` (after `sync` on a quiet system). That captures ext4 metadata, journaling, and `PAD` records (`3,361,705,984 B` campaign block bytes vs `~1,466,359,680 B` combined estimated logical bytes). It does **not** observe the microSD controller's internal Flash Translation Layer (FTL) garbage collection or wear leveling, which can multiply writes further. Any TBW percentage (such as `0.001308%` in E4 at an illustrative `40 TB` TBW and `1×` FTL) is strictly illustrative.

## 8. How does epoch handoff handle producer restarts without a reliable RTC?
Each producer session generates a `ring_epoch` stored in the SHM ring header and copied into each WAL segment header. Because stock Raspberry Pi 5 boards lack a battery-backed RTC, `CLOCK_REALTIME` can step backward or jump. Therefore, `bb_writer` compares `ring_epoch` strictly for **inequality** (`!=`), never ordering segments by epoch or timestamp. Segments are ordered solely by monotonic `segment_id`, and `prev_last_seq` resets to `0` when the epoch changes.

## 9. Why use at-least-once delivery, and how are duplicates detected?
`bb_writer` peeks records from the SHM ring, writes and syncs them to disk, and commits `tail` only afterward. If `SIGKILL` hits after `write()`/`fdatasync()` but before `tail` advances, the restarted writer replays those records instead of silently dropping them (critical for `O_DIRECT` staging). `bb_recover` inserts every recovered `(epoch, seq)` pair into a hash set, counts exact repeats in `dup_seqs`, and reports distinct events in `unique_telemetry_records`.

## 10. How is `bb_recover` fuzz-tested, and what invariants are checked?
`fuzz/fuzz_recover.c` uses LLVM libFuzzer with ASan and UBSan on `x86_64` CI (keeping Pi builds GCC-only). Byte 0 selects `1..4` segments and `STRICT` vs `CRASH_TOLERANT` mode. On every segment it verifies: (1) no crash, (2) no out-of-bounds read, (3) `valid_records + pad_records + discarded_records <= seg_len / 64`, (4) deterministic counters across repeated calls, and (5) `STRICT` never returns `exit 0` if any header or record fails an **independent** bitwise CRC-32C reference (not `src/crc32c.c`).

## 11. How does the in-memory crash simulator (`simfs`) complement `dm-flakey`?
`tests/simfs.c` plugs into the `bb_io_ops` vtable and tracks durable vs volatile 4096 B pages and directory entries in memory. `tests/test_crashsim.c` crashes at every write/sync boundary across all four durability modes, persists a seeded random subset of unsynced pages, optionally tears a page at a 512 B sector boundary, drops unsynced directory entries, and runs `--crash-tolerant --repair` followed by `STRICT`. It catches ordering bugs deterministically in under a second with zero root privileges or card writes.

## 12. What would you improve in a next version?
1. Use power-loss-protected industrial storage (e.g., NVMe or pSLC eMMC) and hardware power-cut relay testing to validate real controller caches beyond `dm-flakey`.
2. Add CRC-verified or checksummed manifest snapshots to accelerate cold-start recovery across very large retention windows without scanning every sealed segment.
3. Support multiple independent producer streams with per-stream sequence tracking rather than funneling through a single SPSC ring.
4. Expose Prometheus-style live metrics over a local Unix socket for fleet monitoring of queue depth, drop counts, and sync tail latency.
