# Design Decisions & Trade-Offs

This document records the key architectural decisions made in **blackbox-flight-recorder**, the alternatives considered, and their concrete engineering trade-offs.

## 1. Pure C11 + POSIX Shared Memory

- **Decision:** Implement the producer, writer, recovery engine, and core libraries in strict C11 (`-std=c11 -Wall -Wextra -Werror -O2`) using POSIX `shm_open` / `mmap` and standard `_Atomic` primitives.
- **Rejected alternative:** Unix domain sockets, pipes, or a higher-level runtime (Python/Go/Rust).
- **Trade-off:** Pipes and sockets require kernel copies and syscalls on every batch, increasing jitter under CPU load. POSIX shared memory keeps the hot path syscall-free on the producer side, at the cost of manual layout management, compile-time `_Static_assert`s, and explicit cross-process startup coordination.

## 2. Single-Producer / Single-Consumer (SPSC) Ring

- **Decision:** Use a lock-free SPSC ring with cache-line-padded `head`, `tail`, and `dropped` counters and `acquire`/`release` memory ordering.
- **Rejected alternative:** Multi-producer/multi-consumer (MPMC) ring or mutex-protected ring.
- **Trade-off:** MPMC requires CAS loops and complicates sequence continuity and drop accounting. A single producer funneling telemetry to a single writer matches a flight-recorder pipeline cleanly and guarantees wait-free push (dropping immediately when full instead of blocking the producer).

## 3. Fixed 64-Byte Records & Header

- **Decision:** Fix both `bb_seg_header_t` and `bb_record_t` at exactly 64 bytes (`sizeof == 64`, 64 records per 4 KiB page/block).
- **Rejected alternative:** Variable-length length-prefixed frames or protobuf/JSON lines.
- **Trade-off:** Fixed 64-byte records match CPU cache lines, align cleanly to 512 B sectors and 4096 B pages, and let `bb_recover` scan arbitrary buffers with simple arithmetic and zero heap allocations. Variable-length framing wastes less space for sparse payloads but complicates torn-tail detection and crash recovery.

## 4. Castagnoli CRC-32C + ARMv8 Acceleration

- **Decision:** Use CRC-32C (`0x82F63B78` reflected) with runtime dispatch via `getauxval(AT_HWCAP)` (`HWCAP_CRC32` under `#if defined(__aarch64__) && defined(__linux__)`) and a slice-by-8 software fallback.
- **Rejected alternative:** Standard IEEE CRC-32 or cryptographic hashes (SHA-256).
- **Trade-off:** CRC-32C has strong burst-error detection and dedicated single-cycle ARMv8 instructions (`__crc32cd`). On Pi 5 (`E2`), hardware dispatch reached `4,664.62 MB/s` (`13.72 ns/rec`) vs `1,242.9 MB/s` (`51.49 ns/rec`) in software — a `3.753×` speedup. Cryptographic hashes protect against deliberate adversaries but are unnecessary for corruption detection and far costlier per record.

## 5. Buffered I/O vs. `fdatasync` vs. `fsync` vs. `O_DIRECT`

- **Decision:** Implement all four durability policies behind one writer binary plus an intentionally weak `naive` (`fwrite` + `fflush`) baseline.
- **Trade-off:**
  - `none` is fast (`48,373.7 ev/s` write-return in E1) but loses `153,640` pre-drop records across 10 `dm-flakey` trials.
  - `fdatasync-batch (100 ms)` hits `49,944.3 ev/s` with `0` drops in E1, `1.071×` block-layer write amp, `71.3 ms` p50 commit latency, and `0` pre-drop lost records in `F6`.
  - `fsync-every (batch 64)` drops throughput to `13,996.8 ev/s` with `8.967×` write amp due to repeated ext4 journal/metadata commits. `fsync-every (batch 1)` saturated the card at `~255.4×` estimated amp in an incomplete 60 s trial and was stopped under budget protection.
  - `odirect (10 ms)` bypasses the page cache and loses `0` pre-drop records in `F6`, but on microSD ext4 dropped to `15,075.3 ev/s` with `7.988×` amp.

## 6. Append-Only `O_DIRECT` with `PAD` Records (No In-Place Rewrites)

- **Decision:** Introduce `BB_EVT_PAD` (`event_type = 5`, `seq = 0`, valid CRC-32C) to fill partial 4096 B blocks before flushing in `odirect` mode, and remove any clean-close flag from `bb_seg_header_t`.
- **Rejected alternative:** Read-modify-write of the last partial 4096 B block, or rewriting block 0 with a clean-close flag on shutdown.
- **Trade-off:** Rewriting an already-synced block risks corrupting valid committed records if power fails mid-rewrite. `PAD` trades a small amount of extra logical/block space for strictly append-only semantics and simpler recovery invariants.

## 7. Seal-Before-Rotate & Directory Synchronization

- **Decision:** Before creating `bb_seg_(N+1).wal`, always run `fdatasync(seg_N_fd)` (even in `none` mode) and `fsync(dir_fd)`.
- **Trade-off:** Calling `fdatasync` on rotation introduces a once-per-segment latency spike (e.g., `378.958 ms` median in `none` mode during E1), reported separately from steady-state commit latency. In exchange, every sealed segment `1..N-1` is guaranteed to satisfy `STRICT` recovery rules.

## 8. At-Least-Once Replay & Duplicate Accounting

- **Decision:** Advance the SHM ring `tail` **only after** writes (and required syncs) complete; track `(epoch, seq)` explicitly in `bb_recover` using a hash set.
- **Rejected alternative:** Advance `tail` immediately upon copying records into userspace.
- **Trade-off:** Advancing early risks silently losing staged records on `SIGKILL` (especially in `odirect` mode). Advancing post-write guarantees at-least-once delivery at the cost of occasional duplicate records after a crash, which `bb_recover` detects and reports in `dup_seqs` rather than hiding.

## 9. `STRICT` vs. `--crash-tolerant` Recovery

- **Decision:** Enforce `STRICT` rules on all sealed segments (`1..N-1`) and on the final segment after clean shutdown. Provide `--crash-tolerant` solely for the final segment after an unclean shutdown or `dm-flakey` drop.
- **Trade-off:** After power loss, buffered writeback can be reordered by offset, so valid records may follow a zero hole in the final segment. `--crash-tolerant` stops at the first bad/zero offset and discards everything after it (backing it up to `.wal.discarded` under `--repair`), guaranteeing that corruption never masquerades as clean data while allowing the directory to return to `STRICT`-clean state.

## 10. Segment Retention Policy

- **Decision:** Keep at most `--max-segments` (default `16`) segments. Allow a temporary extra segment during rotation until the new segment contains successfully synced telemetry.
- **Trade-off:** Bounded disk usage (`16 × 16 MiB = 256 MiB` default) prevents filling the microSD card on long soaks (`E4` retained `4,164,999 / 6,000,000` contiguous records), while evicting empty/`PAD`-only segments first ensures a restart loop cannot wipe out historical telemetry.

## 11. Write-Budget Protection in Benchmarks

- **Decision:** Enforce both a `2.00 GB` logical cap and a hard `5.00 GB` `/sys/block/mmcblk0/stat` block-layer abort guard with crash-safe, fail-closed `CampaignState` accounting (`reserve_run`, `pending_runs`, `block_unknown`, atomic state updates).
- **Trade-off:** Added state-management complexity in `chaos/run_benchmarks.py`, but directly prevented runaway microSD wear when `fsync-batch1` hit `~255.4×` estimated amplification and allowed clean budget-protected termination.
