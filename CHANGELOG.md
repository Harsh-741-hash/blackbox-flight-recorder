# Changelog

## [v1.0.6] - 2026-12-21

- The example systemd unit no longer restarts the writer after exit 3. The writer uses that code when it refuses a damaged log.
- The README and docs link to `results/eval_summary_v2.csv`, which has the clearer labels.

The programs and the WAL format are unchanged.

## [v1.0.5] - 2026-12-21

- The writer refuses to start if repairing the log would discard valid records after a damaged one. `--accept-discard` repairs anyway. Any startup repair that discards data now prints the counts and the backup path.
- Restarting the producer with the same epoch no longer loses data while the writer runs. Each ring now has an instance ID and the ring version is 2, so upgrade the producer and writer together.
- `bb_recover` reports `valid_after_discard`, the number of valid records that crash-tolerant repair would remove.
- The README no longer pairs one run's throughput with another run's p99. The fuzzing notes state scope instead of execution counts.
- `results/eval_summary_v2.csv` repeats the v1.0 results with clearer labels. F6 losses have their own `lost_acked` column. The original CSV is unchanged.

The WAL format is unchanged.

## [v1.0.4] - 2026-12-21

- Recovery now warns about missing records at the start of any producer epoch, even when every surviving CRC is valid. A retained suffix uses the previous sequence in its segment header.
- Benchmark summaries use recorded storage, requested duration and stress settings. Mixed or unknown storage is labeled explicitly.

## [v1.0.3] - 2026-12-21

- Reject report paths that alias benchmark inputs or each other. Stage both reports before replacing either file.
- Count failed E1 attempts in write totals and report the actual repetition count. Only completed runs contribute to performance measurements.
- Reject duplicate, failed and unsupported F6 trials while accepting validated subsets.
- Clarify the latency histogram limit in the technical FAQ.

## [v1.0.2] - 2026-12-21

- Show exact p99 medians when enough runs fall below the histogram limit. Mark uncertain medians as lower bounds.
- Reject missing benchmark inputs and empty reports before writing output files.
- Read F6 JSON records regardless of field order, spacing or CI timestamps.
- Explain the single-record sync timeout and separate historical measurements from subsequent CI checks. The [technical FAQ](docs/technical-faq.md) covers recovery, storage and fault testing.

## [v1.0.1] - 2026-12-21

- Run the C and Python suites in temporary RAM storage with `bash scripts/test_ram.sh`. The command fails if pytest skips a test.
- Keep new libFuzzer inputs in `build/fuzz-generated` so the original seeds stay unchanged.
- Show missing F6 results separately from measured zero loss. Keep the rate-ramp legend for new datasets and reserve historical captions for the published data.
- Validate both the CSV summary and plot dataset before restoring v1.0 annotations with `--v1-evidence`.
- Clarify when the writer releases ring slots, how retention affects recovery and what the Pi measurements cover.

The WAL format and recorder binaries are unchanged.

## [v1.0] - 2026-12-21

First stable release of the C11 telemetry recorder for Linux on x86-64 and ARM64.

### Highlights

- C11 recorder that builds with `-Werror`. `gcc -fanalyzer` reports nothing.
- Single-producer, single-consumer ring in shared memory: 65,536 slots of 64 B, head and tail on separate cache lines, acquire/release ordering.
- CRC-32C uses the ARMv8 instruction when the CPU has it and a slice-by-8 table otherwise. The instruction gave a 3.753× speedup on the Raspberry Pi 5 in E2.
- Append-only log in segments, format `BBWAL001`, with 64 B headers and records. Headers store the boot ID, the epoch and the previous sequence. Direct I/O blocks are filled with `PAD` records. The writer syncs a segment before starting the next, and deletes old ones only when newer telemetry is synced.
- Four sync modes: `none`, `fdatasync-batch`, `fsync-every` and `odirect`. `fsync-every` calls `fdatasync()` per batch. A separate `naive` writer uses `fwrite` and `fflush` as a weak baseline.
- Recovery uses strict checks for sealed segments. `--crash-tolerant --repair` handles an unclean final segment and saves the discarded tail in a `.wal.discarded` file.
- Fault tests F1–F5, and F6 with 40/40 `dm-flakey` trials passing on ext4. The `simfs` crash simulator checks 898 images. CI runs ASan, UBSan and TSan on x86-64 and ARM64. libFuzzer covers the single-segment scanner.
- README, architecture notes, design decisions, technical FAQ and a generated format page. A demo GIF, the plot data and 4 figures.

### Reproducibility and measurement details

- Corrected the durability docs. `fsync-every` calls `fdatasync()` per batch, and the rotation steps now match `src/wal_io.c`.
- Corrected percentiles beyond the histogram limit of 2^32 ns = 4,294.967 ms. They used to show the maximum as if it were exact, and are now marked as lower bounds. This affects 3/3 `fsync-batch64` runs, and p99 and p99.9 in 3/3 `odirect-10ms` runs. The `odirect-10ms` p50 was in range in 2/3 runs and over in 1/3. Added 10 regression tests and hatched bars in the E1 figure.
- Added a sanitized `results/plot_data.json` so `python3 analysis/plot_graphs.py` works from a clean checkout.
- Added `make fuzz-smoke`. Checked that the README's RAM example runs in one shell.
- Added `.gitattributes` so Windows checkouts keep LF line endings and leave the images and fuzz seeds alone.
- Corrected the documented byte order of the record magic. `0x42425231` ("BBR1") is stored as `31 52 42 42`, which reads "1RBB" in ASCII.
- Clarified the 9 steps from producer to recovery, and when each mode releases a slot.

### Supported platforms and limits

- Runs on Linux, `x86_64` and `aarch64`. Tested on a Raspberry Pi 5 with microSD and RAM storage, and on GitHub Actions with `ubuntu-latest` and `ubuntu-24.04-arm`.
- The first E1 run of `fsync-batch1` (r0) timed out at 60 s. The card received 306,475,008 B for an estimated ~1.2 MB of log data, which is ~255.4× as much. The other `fsync-batch1` runs in E1 and E1b were skipped to stay under the 5.00 GB limit.
- The recorder has no aviation or automotive certification. `dm-flakey` tests when the recorder syncs. It cannot show whether a microSD card survives a power cut. The card wear percentages are rough.

### License

MIT License. Copyright (c) 2026 Harsh Sharma.
