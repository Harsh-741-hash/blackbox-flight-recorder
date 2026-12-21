# Changelog

All notable changes to **blackbox-flight-recorder** are documented here.

## [v1.0] — Unreleased Candidate

This release candidate completes all seven planned phases. No Git tag or GitHub Release has been published yet.

### Highlights
- **Pure C11 telemetry recorder** compiled cleanly under `-std=c11 -Wall -Wextra -Werror -O2` and `gcc -fanalyzer`.
- **Lock-free POSIX shared-memory SPSC ring** (`65,536 × 64 B` = `4 MiB`), cache-line padded `head`/`tail`/`dropped`, `acquire`/`release` memory ordering, and `_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2)`.
- **Castagnoli CRC-32C** with runtime ARMv8 `__crc32cd` dispatch (`getauxval(AT_HWCAP)`) and slice-by-8 software fallback (`3.753×` speedup on Raspberry Pi 5 in `E2`).
- **Append-only segmented WAL (`BBWAL001`)**: fixed 64 B headers and records, `boot_id`, `ring_epoch`, `prev_last_seq`, `O_DIRECT` + `BB_EVT_PAD` filler, seal-before-rotate, and safe retention eviction.
- **Durability modes**: `none`, `fdatasync-batch`, `fsync-every` (calls `fdatasync()` per batch), `odirect`, and deliberately weak `naive` baseline (`fwrite` + `fflush`).
- **Crash recovery & repair**: `STRICT` mode for sealed segments and `--crash-tolerant --repair` for unclean final segments (saving discarded tail bytes to `.wal.discarded`).
- **Verification suite**: `F1–F5` chaos harness, `F6` 40/40 `ext4` `dm-flakey` `drop_writes` trials, `simfs` crash simulator (`898` images), ASan/UBSan + TSan on `x86_64` and `arm64` CI, and `clang` libFuzzer harness (`5,801,564` executions in `61 s` at `a83d8b3`, CI run `50771562235`).
- **Portfolio documentation & demo**: `README.md`, `docs/architecture.md`, `docs/design-decisions.md`, script-generated `docs/format.md`, 12-Q `docs/interview.md`, `docs/demo.gif`, sanitized `results/plot_data.json`, and 4 Matplotlib figures.

### Final Pre-Release Corrective Pass
- Corrected durability docs to reflect that `fsync-every` calls `fdatasync()` per batch and matched the exact rotation sequence in `src/wal_io.c`.
- Corrected histogram overflow reporting (`2^32 ns = 4,294.967 ms` limit): `fsync-batch64` (3/3 reps) and `odirect-10ms` (p99/p99.9 3/3 reps; p50 mixed 2/3 in-range, 1/3 overflow) are explicitly marked censored instead of reporting `max_ns` fallbacks as exact percentiles. Added 10 regression tests and hatched/annotated overflow bars in `e1_throughput_latency.png`.
- Added tracked sanitized `results/plot_data.json` so `python3 analysis/plot_graphs.py` works from a clean checkout.
- Added `make fuzz-smoke` target (linking `src/wal_io.c` and feature-test macros) and verified single-shell RAM-backed Quickstart.
- Added `.gitattributes` to enforce LF line endings on scripts/sources and protect binary assets (`*.gif`, `*.png`, `fuzz/corpus/*`) on Windows Git archives.
- Corrected record magic on-disk byte documentation (`0x42425231`, mnemonic `"BBR1"`, LE bytes `31 52 42 42`, ASCII `"1RBB"`).
- Clarified the 9-stage event lifecycle and per-mode SHM `tail` advancement vs durability vs recovery semantics.

### Supported Platforms & Deviations
- **Supported:** Linux (`x86_64` and `aarch64`). Tested on Raspberry Pi 5 (microSD `ext4` + `tmpfs`) and GitHub Actions (`ubuntu-latest` and `ubuntu-24.04-arm`).
- **Approved deviation:** `E1` `fsync-batch1` `r0` timed out at `60 s` (`~1.2 MB` logical est. / `306,475,008 B` block, `~255.4×` est.); remaining `E1` and `E1b` runs were skipped under the `5.00 GB` budget guard.
- **Caveats:** No aviation/automotive certification or standards compliance is claimed. `dm-flakey` validates block-layer sync discipline, not physical microSD power-loss survival or controller caches. TBW percentages are illustrative only.

### License
MIT License — Copyright (c) 2026 Harsh Sharma.
