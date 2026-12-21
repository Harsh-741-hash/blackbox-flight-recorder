# Design Decisions & Trade-Offs

Navigation: [README](../README.md) · [Architecture](architecture.md) · [WAL Format](format.md) · [Interview Q&A](interview.md) · [Benchmark CSV](../results/eval_summary.csv)

This document records the key architectural decisions made in **blackbox-flight-recorder**, rejected alternatives, and honest engineering trade-offs.

## 1. Pure C11 + POSIX Shared Memory

- **Decision:** Implement producer, writer, recovery engine, and core libraries in strict C11 (`-std=c11 -Wall -Wextra -Werror -O2`) using POSIX `shm_open` / `mmap` and standard `_Atomic` primitives.
- **Rejected alternative:** Unix domain sockets, pipes, or a higher-level runtime.
- **Trade-off:** Pipes and sockets require kernel copies and syscalls per batch, increasing jitter under load. Shared memory keeps the producer hot path syscall-free at the cost of manual layout assertions and explicit startup coordination.

## 2. Single-Producer / Single-Consumer (SPSC) Ring

- **Decision:** Lock-free SPSC ring with cache-line-padded `head`, `tail`, and `dropped` counters and `acquire`/`release` memory ordering.
- **Rejected alternative:** MPMC ring or mutex-protected ring.
- **Trade-off:** MPMC requires CAS loops and complicates sequence continuity. SPSC matches a single telemetry stream cleanly and provides non-blocking push with explicit drop counting.

## 3. Fixed 64-Byte Records & Header

- **Decision:** Fix both `bb_seg_header_t` and `bb_record_t` at 64 bytes (`64` slots per 4 KiB block).
- **Rejected alternative:** Variable-length length-prefixed frames or JSON lines.
- **Trade-off:** Fixed slots align to cache lines, 512 B sectors, and 4096 B pages, enabling zero-allocation scanning in `recover_core.c`. Sparse payloads waste bytes compared to variable-length encoding.

## 4. Castagnoli CRC-32C + ARMv8 Acceleration

- **Decision:** Use CRC-32C (`0x82F63B78` reflected) for accidental-corruption detection, with runtime dispatch via `getauxval(AT_HWCAP)` (`HWCAP_CRC32` under `#if defined(__aarch64__) && defined(__linux__)`) and a slice-by-8 software fallback.
- **Rejected alternative:** IEEE CRC-32 or cryptographic hashes.
- **Trade-off:** Hardware CRC instructions on ARM64 significantly cut per-record CPU overhead (`E2`: `4,664.62 MB/s`, `13.72 ns/rec` hw vs `1,242.9 MB/s`, `51.49 ns/rec` sw — `3.753×` speedup on Pi 5). CRC-32C detects accidental corruption; it does **not** authenticate data against deliberate modification (and an unkeyed cryptographic hash alone would not authenticate against an adversary either without a key/MAC).

## 5. Durability Policies & the `fsync-every` CLI Name

- **Decision:** Implement four WAL policies (`none`, `fdatasync-batch`, `fsync-every`, `odirect`) plus the deliberately weak `naive` (`fwrite` + `fflush`) baseline.
- **Important implementation note:** The CLI mode named `fsync-every` calls **`fdatasync()` (`bb_fdatasync_retry`)** after every submitted batch — not `fsync()`. Directory metadata operations (`bb_fsync_dir`) call `fsync()`. We preserve the existing CLI identifier and document the exact underlying syscall.
- **Trade-off (`E1`, 3 reps, Pi 5 microSD `ext4`, histogram limit `4,294.967 ms = 2^32 ns`):**
  - `none`: `48,373.7 ev/s` (write-return only, not durable on power loss), `1.004×` block amp; lost `153,640` pre-drop records in `F6`.
  - `fdatasync-batch (100 ms)`: `49,944.3 ev/s`, `0` drops, `71.303 / 121.635 / 142.606 ms` durable commit (in range), `1.071×` block amp; lost `0` in `F6`.
  - `fsync-every (batch 64)`: `13,996.8 ev/s`, `883,237` drops, `8.967×` amp; commit latency overflowed the `2^32 ns` histogram in 3/3 runs (`365,296` overflow samples, `≥4,294.967 ms`, max `4,739.417 ms`).
  - `fsync-every (batch 1)`: incomplete 60 s timeout (`~1.2 MB` logical est. / `306,475,008 B` block, `~255.4×` est.); remaining runs skipped under the approved `5.00 GB` budget guard.
  - `odirect (10 ms)`: `15,075.3 ev/s`, `850,787` drops, `7.988×` amp; `228,858` overflow samples across 3/3 runs (p50 mixed censoring: `4,160.750 ms` median with 2/3 in-range and 1/3 overflow; p99/p99.9 censored `≥4,294.967 ms`, max `4,678.368 ms`); lost `0` in `F6`.

## 6. Append-Only `O_DIRECT` with `PAD` Records

- **Decision:** Fill partial 4096 B `O_DIRECT` blocks with valid-CRC `BB_EVT_PAD` records (`event_type = 5`, `seq = 0`) instead of rewriting partial blocks in place, and omit any clean-close flag from block 0 (`bb_seg_header_t`).
- **Rejected alternative:** Read-modify-write of partial 4 KiB blocks or rewriting block 0 on clean shutdown.
- **Trade-off:** Avoids exposing already-committed records to mid-rewrite corruption at a small space cost.

## 7. Seal-Before-Rotate & Directory Synchronization

- **Decision:** Seal segment `N` with `fdatasync(seg_N_fd)` (even in `none` mode), close it, exclusively create segment `N+1`, and immediately call `fsync(dir_fd)`.
- **Trade-off:** Introduces a once-per-segment seal spike (e.g., `378.958 ms` median in `none` mode during `E1`), reported separately from steady-state latency, in exchange for `STRICT`-safe sealed segments.

## 8. SHM Tail Advancement & At-Least-Once Replay

- **Decision:** In `odirect` mode, keep staged records unacked in SHM until both `write()` and `fdatasync()` succeed. In buffered modes (`none`, `fdatasync-batch`), advance `tail` after `write()` completes (with `fdatasync-batch` rolling back `total_ack` if an immediately due `fdatasync()` fails). In `fsync-every`, advance after `write()` + `fdatasync()`.
- **Trade-off:** Guarantees no silent loss of `odirect` staged records on `SIGKILL`, while accepting possible duplicates on replay (`dup_seqs` in `bb_recover`). It does **not** guarantee exactly-once delivery or power-loss survival of unsynced buffered writes.

## 9. `STRICT` vs. `--crash-tolerant` Recovery

- **Decision:** Enforce `STRICT` on sealed segments (`1..N-1`) and clean final segments; allow `--crash-tolerant` solely on the final segment after an unclean shutdown or `dm-flakey` drop.
- **Trade-off:** Stops at the first zero/invalid slot on the final segment (saving discarded bytes to `.wal.discarded` under `--repair`), returning the directory to `STRICT`-clean state without hiding corruption.

## 10. Segment Retention Policy

- **Decision:** Cap retained segments at `--max-segments` (default `16`), allowing a temporary extra segment until the replacement contains successfully synced telemetry.
- **Trade-off:** Bounds storage (`E4` retained `4,164,999 / 6,000,000` contiguous records) and prevents empty restart loops from evicting real telemetry.

## 11. Fixed-Range Log-Linear Histogram (`2^32 ns` Cap)

- **Decision:** Fixed 2 KiB log-linear histogram (`32 octaves × 8 sub-buckets`, `<= 12.5%` bin width) covering `[0, 2^32) ns` (`~4,294.967 ms`), with `overflow_count` and exact `max_ns`.
- **Limitation & future work:** In `include/latency_hist.h`, `bb_hist_quantile()` returns `max_ns` as a fallback when a requested quantile lands in overflow. Analysis scripts therefore evaluate overflow per run and report censored quantiles as `≥4,294.967 ms` (never as exact percentiles). Extending the histogram range (e.g., to `2^36 ns` / `68.7 s`) is future work and is **not** retroactively applied to collected data.

## 12. Write-Budget Protection in Benchmarks

- **Decision:** `2.00 GB` logical cap and `5.00 GB` `/sys/block/mmcblk0/stat` hard abort guard with fail-closed `CampaignState`.
- **Trade-off:** Extra state-management complexity in `chaos/run_benchmarks.py`, which successfully halted runaway microSD wear during `fsync-batch1`.
