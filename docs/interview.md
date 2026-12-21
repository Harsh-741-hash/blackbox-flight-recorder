# Engineering Interview Q&A (12 Questions)

Navigation: [README](../README.md) · [Architecture](architecture.md) · [Design Decisions](design-decisions.md) · [WAL Format](format.md) · [Benchmark CSV](../results/eval_summary.csv)

Concise, technically accurate answers grounded in the actual implementation and measured Pi 5 / CI results.

## 1. How does the lock-free SHM ring avoid data races and false sharing?
It uses a single-producer/single-consumer (SPSC) ring mapped via `shm_open` + `mmap(MAP_SHARED)` with `_Alignas(64)` separating `head`, `tail`, and `dropped` onto distinct cache lines (`offsets 64, 128, 192`). On startup, `bb_producer` initializes metadata first and release-stores `magic` **last**; `bb_writer` acquire-loads `magic`. During streaming, the producer writes the 64-byte slot and release-stores `head + 1`; the consumer acquire-loads `head`, reads the slot, writes (and syncs where required by mode), and release-stores `tail + ack`. `_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2)` ensures lock-free 64-bit atomics across processes.

## 2. Why did you choose CRC-32C over IEEE CRC-32 or a cryptographic hash?
CRC-32C (Castagnoli) detects accidental corruption well and maps directly to ARMv8 hardware CRC instructions (`__crc32cd`). Runtime dispatch via `getauxval(AT_HWCAP)` (`HWCAP_CRC32`) uses hardware instructions on ARM64 and falls back to a slice-by-8 LUT elsewhere. On Raspberry Pi 5 (`E2`, 10M × 64 B in RAM, CPU 0), hardware CRC-32C achieved `4,664.62 MB/s` (`13.72 ns/rec`) versus `1,242.9 MB/s` (`51.49 ns/rec`) in software — a `3.753×` speedup with identical checksum (`0xA0FBA3B4`). Defending against deliberate adversarial tampering would require a keyed MAC (e.g., HMAC/AEAD), not an unkeyed hash alone, and is outside this corruption-detection threat model.

## 3. How do `fdatasync-batch`, `fsync-every`, and `O_DIRECT` compare on the Pi 5?
First, note an implementation detail: the CLI mode named `fsync-every` calls **`fdatasync()` (`bb_fdatasync_retry`)** after every submitted batch (not `fsync()`). Only directory operations call `fsync()`. In `E1` (`50,000 ev/s` offered, 3 repeats on Pi 5 microSD `ext4`):
- `fdatasync-batch (100 ms)` committed `49,944.3 ev/s`, `0` drops, `71.303 / 121.635 / 142.606 ms` durable commit latency (in range), and `1.071×` block-layer write amp.
- `fsync-every (batch 64)` dropped to `13,996.8 ev/s`, `883,237` drops, `8.967×` amp, and overflowed the `2^32 ns` (`4,294.967 ms`) histogram in 3/3 runs (`365,296` overflow samples; p50/p99/p99.9 are censored `≥4,294.967 ms`, max `4,739.417 ms`).
- `odirect (10 ms)` dropped to `15,075.3 ev/s`, `850,787` drops, `7.988×` amp, and `228,858` overflow samples (p50 `4,160.750 ms` with mixed censoring `2/3` in-range and `1/3` overflow; p99/p99.9 censored `≥4,294.967 ms`, max `4,678.368 ms`).
- `none` measures write-return only (`48,373.7 ev/s`) and lost `153,640` pre-drop records across 10 `dm-flakey` trials, whereas `batch100` and `odirect` lost `0`.

## 4. Why use `PAD` records in `O_DIRECT` mode instead of rewriting partial blocks?
`O_DIRECT` requires `4096 B`-aligned writes. Rewriting a previously synced partial 4 KiB block in place (or updating a clean-close flag in block 0) exposes already-committed records to corruption if power fails mid-write. Filling remaining slots with valid-CRC `BB_EVT_PAD` records (`event_type = 5`, `seq = 0`) keeps every segment strictly append-only at a small space cost.

## 5. What is the difference between a torn tail and a zero hole?
A **torn tail** is an all-zero run (or `1..63 B` partial record) reaching EOF of the **final** segment, expected after an abrupt crash or unsynced write. In `STRICT` mode, it returns `exit 2` (`WARN`) and can be truncated with `--repair`. A **zero hole** is an all-zero 64-byte slot followed by non-zero data (or inside any sealed non-final segment); in `STRICT` mode it returns `exit 3` (`CORRUPT`). In `--crash-tolerant` mode on the final segment, scanning stops at the first zero or invalid slot and discards everything after it.

## 6. What does `dm-flakey` actually prove, and what are its limitations?
In `F6` (40 trials on `ubuntu-latest` `ext4`, commit `76b5001`, CI run `50705863922`), `dm-flakey` silently dropped writes after a random `t_drop` while `fdatasync`/`fsync` returned `0`. Comparing against a separate-filesystem sidecar oracle showed `0` lost pre-drop records for `batch100` and `odirect`, versus `153,640` lost for `none` and `136,653` lost for `naive`. However, `dm-flakey` operates at the Linux block layer — it does **not** model hardware write reordering, torn 512 B sectors, or a microSD card's volatile internal cache. It validates sync discipline, not physical microSD power-loss survival.

## 7. Why can block-layer write amplification differ from NAND wear and TBW?
We measure block-layer writes from `/sys/block/mmcblk0/stat` (after `sync` on a quiet system). That captures ext4 metadata, journaling, and `PAD` records (`3,361,705,984 B` campaign block bytes vs `~1,466,359,680 B` combined estimated logical bytes). It does **not** observe the microSD controller's internal Flash Translation Layer (FTL) garbage collection or wear leveling. Any TBW percentage (such as `0.001308%` in `E4` at an illustrative `40 TB` TBW and `1×` FTL) is strictly illustrative.

## 8. How does epoch handoff handle producer restarts without a reliable RTC?
Each producer session generates a `ring_epoch` stored in the SHM ring header and copied into each WAL segment header. Because stock Raspberry Pi 5 boards lack a battery-backed RTC, `CLOCK_REALTIME` can step. Therefore, `bb_writer` compares `ring_epoch` strictly for **inequality** (`!=`), never ordering segments by epoch or timestamp. Segments are ordered solely by monotonic `segment_id`, and `prev_last_seq` resets to `0` when the epoch changes.

## 9. When does SHM `tail` advance, and how are duplicates handled?
It depends on the mode:
- In `odirect`, `tail` advances **only after** both `write()` and `fdatasync()` succeed (staged records stay unacked via `skip = writer.staged_count`).
- In `fsync-every`, `tail` advances after `write()` and `fdatasync()` complete (rolled back if `fdatasync()` fails).
- In `fdatasync-batch`, `tail` advances after `write()` completes (rolled back only if an immediately due `fdatasync()` fails); durable counters and the oracle advance only after `fdatasync()` succeeds.
- In `none`, `tail` advances after `write()` (not power-loss durable).
After a `SIGKILL` replay, `bb_recover` tracks `(epoch, seq)` in a hash set, counts exact repeats in `dup_seqs`, and reports distinct events in `unique_telemetry_records`. It is **not** exactly-once delivery.

## 10. How is `bb_recover` fuzz-tested, and what invariants are checked?
`fuzz/fuzz_recover.c` runs under LLVM libFuzzer with ASan and UBSan on `x86_64` CI (keeping Pi builds GCC-only). Byte 0 selects `1..4` segments and `STRICT` vs `CRASH_TOLERANT` mode. It verifies: (1) no crash, (2) no out-of-bounds read, (3) `valid_records + pad_records + discarded_records <= seg_len / 64`, (4) deterministic counters across repeated calls, and (5) `STRICT` never returns `exit 0` if any header or record fails an **independent** bitwise CRC-32C reference. At commit `a83d8b3` (CI run `50771562235`), it ran `5,801,564` executions in `61 s` with zero reported sanitizer defects. That smoke run exercises the single-segment scanner (`bb_recover_scan_ex`); directory-level aggregation and repair are covered by integration tests and `simfs`.

## 11. How does the in-memory crash simulator (`simfs`) complement `dm-flakey`?
`tests/simfs.c` plugs into the `bb_io_ops` vtable and tracks durable vs volatile 4096 B pages and directory entries in memory. `tests/test_crashsim.c` crashes at every write/sync boundary across all four durability modes (`898` simulated images + `24` retention cases + `4` failed-backup retries), persists a seeded random subset of unsynced pages, optionally tears a page at a 512 B sector boundary, drops unsynced directory entries, and runs `--crash-tolerant --repair` followed by `STRICT`. It catches ordering bugs deterministically with zero root privileges or card writes.

## 12. What would you improve in a next version?
1. Widen the latency histogram beyond `2^32 ns` (e.g., `2^36 ns` / `68.7 s`) so multi-second SD stalls do not overflow into `max_ns` censoring.
2. Test on power-loss-protected industrial storage (pSLC eMMC / NVMe) with hardware power-cut relay testing beyond `dm-flakey`.
3. Add checksummed manifest snapshots to accelerate cold-start recovery across large retention windows.
4. Support multiple independent producer streams with per-stream sequence tracking.
