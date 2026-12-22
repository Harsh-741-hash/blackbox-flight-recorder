# blackbox-flight-recorder

[![CI](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml/badge.svg)](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml)

What survives if the process writing your telemetry dies halfway through a batch?

This Linux recorder splits capture and storage between two C11 processes. The producer keeps filling a shared-memory ring while the writer restarts. The writer can replay records still in the ring, and the recovery tool checks the log one 64-byte record at a time.

![Demo of crash recovery, live telemetry, and CRC fault detection](docs/demo.gif)

The demo kills the writer with `SIGKILL` on a Raspberry Pi 5, restarts it, and recovers all 55,000 records. Then it flips a bit to show how the CRC check catches damage. The demo runs in RAM. A power cut would also erase the ring.

On the Pi’s microSD card, syncing every 100 ms kept up with a requested 50,000 events/s and dropped nothing. Across three runs the median throughput was 49,944 events/s and the median p99 was 121.6 ms. [Compare the other modes](#measured-results) before picking a sync interval.

This is an experimental recorder for Linux. It has no aviation or automotive safety certification.

## How it works

```mermaid
flowchart LR
    P["bb_producer<br/>creates records"] -->|"push"| R["Shared-memory ring<br/>65,536 slots of 64 B"]
    R -->|"read a batch"| W["bb_writer<br/>syncs to WAL"]
    W -->|"append"| D["WAL segments<br/>bb_seg_000001.wal ..."]
    W -.->|"last synced number"| O["Oracle file<br/>F6 tests only"]
    D -->|"scan"| V["bb_recover<br/>checks and repairs"]
```

The producer usually runs on core 0 and the writer on core 1. The ring takes 4 MiB. Each segment starts with a 64 B header, and every header and record has its own CRC-32C.

The writer advances `tail` when the producer can reuse a slot. [When that happens](docs/architecture.md) depends on the mode.

| Mode | Sync call | When `tail` advances | Role |
|---|---|---|---|
| `none` | None on append; `fdatasync()` on seal only | After `write()` | Control. A power cut can lose data. |
| `fdatasync-batch` | Periodic `fdatasync()` every `--sync-ms` | After `write()` and any sync due on this append succeeds | Trades a short loss window for speed |
| `fsync-every` | `fdatasync()` after every batch, despite the name | After `write()` + `fdatasync()` | Syncs each batch. Writes far more to the card. |
| `odirect` | 4096 B aligned `O_DIRECT` + `PAD` + `fdatasync()` | After `write()` + `fdatasync()` | Skips the page cache. Never rewrites a block. |
| `naive` | `fwrite()` + `fflush()` only | After `fwrite()` + `fflush()` | Buffered I/O baseline |

A free slot does not mean its record is on disk. `O_DIRECT` alone does not make data survive a power cut, which is why that mode also syncs. After a crash the writer can store the same record twice. CRC-32C catches accidental damage. It does not stop someone who edits the log on purpose.

---

## Quickstart on Linux

### Dependencies

| Goal | Packages |
|---|---|
| Build the recorder | `gcc`, `make` (Linux `x86_64` or `aarch64`) |
| Run the C tests | `gcc`, `make` |
| Run all Python tests, demo included | `python3`, `python3-pytest`, `strace`, `tmux`, `asciinema`, plus the plotting packages below |
| Draw the plots | `python3`, `matplotlib`, `numpy` (`analysis/requirements.txt`) |
| Regenerate the format doc and fuzz seeds | `python3` and the compiled `build/` binaries |
| Fuzz on `x86_64` (optional) | `clang` with libFuzzer. The Pi builds use only `gcc`. |

### Build and test

```bash
make && make test
pytest -q
make sanitizers        # ASan/UBSan + TSan/UBSan (on ARM64, may need vm.mmap_rnd_bits=28)
make chaos-smoke       # F1–F5 smoke tests in RAM (/dev/shm)
```

### Run the tests in RAM on a Raspberry Pi

On Raspberry Pi OS or Debian, run this from the repository root.

```bash
bash scripts/test_ram.sh
```

Install the compiler, build tools, Python, pytest, strace, tmux and asciinema listed above first. The script needs an executable `tmpfs` at `/tmp`, shared memory at `/dev/shm` and internet access. If pip is missing, it downloads Debian’s `python3-pip-whl` package and extracts it without sudo.

The script copies the sources into RAM, installs the plotting dependencies there, rebuilds the recorder and runs `make test` and pytest. Any skipped test fails the run. It removes the temporary directory on exit, so each run downloads fresh wheels and leaves system Python unchanged. Run sanitizers and chaos smoke tests separately with the commands above.

### Record and recover 10,000 events in RAM

```bash
bash -euo pipefail -c '
  WAL_DIR=$(mktemp -d /dev/shm/bb_quick_XXXXXX)
  SHM_NAME="/bb_quick_$$"
  W_PID="" P_PID=""
  cleanup() {
    [ -n "$P_PID" ] && kill "$P_PID" 2>/dev/null || true
    [ -n "$W_PID" ] && kill "$W_PID" 2>/dev/null || true
    rm -f "/dev/shm${SHM_NAME}"
    rm -rf "$WAL_DIR"
  }
  trap cleanup EXIT

  ./build/bb_writer \
    --dir "$WAL_DIR" --name "$SHM_NAME" \
    --mode fdatasync-batch --sync-ms 100 \
    --seg-bytes 1048576 --wait-ring 10000 &
  W_PID=$!

  ./build/bb_producer \
    --name "$SHM_NAME" --rate 10000 --count 10000 &
  P_PID=$!

  wait "$P_PID"
  P_PID=""
  wait "$W_PID"
  W_PID=""
  ./build/bb_recover --dir "$WAL_DIR" --strict --dump-last 5 --json
'
```

If the newest segment has valid records after a damaged one, the writer exits 3 and changes nothing. Inspect the log with `bb_recover`, then pass `--accept-discard` to move everything from the damaged record onward into a `.wal.discarded` file and continue.

### Run the terminal demo

```bash
bash scripts/demo.sh
```

---

## Measured results

The tests have short names. E1 and E1b measure speed, E2 the CRC, E3 and F1 to F6 what happens after faults, and E4 a 10-minute run under load.

These numbers come from one benchmark session on a Raspberry Pi 5 on 21 Dec 2026. The F6 trials ran on GitHub Actions. The results are in the [summary CSV](results/eval_summary_v2.csv). Its byte columns are totals across trials, and `lost_acked` holds the F6 losses. The [original CSV](results/eval_summary.csv) has the same values under the v1.0 labels. It and the [plot data](results/plot_data.json) stay fixed so you can reproduce the figures. [Later CI runs](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml) repeat the fault tests on fresh runners. Their loss counts can vary.

The highest estimated write amplification came from the slowest E1 workload. Syncing after every record timed out at 5,000 events/s. In 60 seconds the block device reported about 306 MB written for an estimated 1.2 MB of log data. The remaining single-record trials were skipped to limit card wear.

### E1: throughput, latency and write amplification

The completed modes ran at a target of 50,000 events/s. Rates are medians across three runs. Drops are totals. Each E1 run lasted 10 s. The histogram stops at 4,294.967 ms, so ≥ marks a lower bound. For `none` and `naive` the latency ends when the write or flush returns, before the data is synced.

Latency is measured from the producer timestamp, so it includes time queued in the ring. In the modes that could not keep up, most of the multi-second p50 is spent waiting in the ring.

| Mode | Latency kind | Committed (ev/s) | Drops | p50 / p99 / p99.9 (ms) | Max (ms) | Block Amp |
|---|---|---:|---:|---|---:|---:|
| `none` | write-return only | 48,373.7 | 0 | 0.557 / 285.213 / 381.195 | 389.519 | 1.004× |
| `fdatasync-100ms` | durable commit | 49,944.3 | 0 | 71.303 / 121.635 / 142.606 | 152.439 | 1.071× |
| `fdatasync-10ms` | durable commit | 49,969.4 | 0 | 14.156 / 26.214 / 35.652 | 49.797 | 1.466× |
| `fsync-batch64` | durable commit | 13,996.8 | 883,237 | ≥4,294.967 / ≥4,294.967 / ≥4,294.967 *(3/3 ovf)* | 4,739.417 | 8.967× |
| `fsync-batch1` | *(timeout)* | — | — | *(60 s timeout, incomplete trial)* | — | ~255.4× *(est.)* |
| `odirect-10ms` | durable commit | 15,075.3 | 850,787 | 4,160.750 *(2/3 in-range)* / ≥4,294.967 / ≥4,294.967 | 4,678.368 | 7.988× |
| `naive` | `fflush()`-return | 49,997.8 | 0 | 0.557 / 1.016 / 1.114 | 1.125 | 1.003× |

Some samples went past the end of the histogram, in 3/3 runs of two modes: 365,296 samples for `fsync-batch64` and 228,858 for `odirect-10ms`. The other modes had 0.

Closing a segment needs one last sync. Its median time was 378.958 ms for `none`, 8.232 ms for `fdatasync-100ms` and 4.770 ms for `fdatasync-10ms`. For `fsync-batch64` and `odirect-10ms` it was 0.002 ms.

![E1 throughput and latency comparison](analysis/figures/e1_throughput_latency.png)

### E1b: 2-second bursts

Each step lasted 2 seconds, so these rates may not hold for longer runs.

| Mode | Offered (ev/s) | Enqueued (ev/s) | Committed (ev/s) | Drops | Block Amp |
|---|---:|---:|---:|---:|---:|
| `none` | 200,000 | 195,560.0 | 178,851.9 | 8,880 | 1.004× |
| `fdatasync-100ms` | 200,000 | 200,000.0 | 196,497.7 | 0 | 1.017× |
| `fdatasync-10ms` | 200,000 | 200,000.0 | 199,242.7 | 0 | 1.093× |
| `fsync-batch64` | 200,000 | 47,008.0 | 14,038.1 | 305,984 | 8.922× |
| `odirect-10ms` | 200,000 | 47,967.5 | 15,026.0 | 304,065 | 7.009× |

![E1b offered-rate ramp](analysis/figures/e1b_rate_ramp.png)

### E2: CRC-32C in software and hardware

This ran on CPU 0 of the Pi 5 over 10M × 64 B records in RAM. Both versions gave the same checksum, `0xA0FBA3B4`.

| Implementation | Throughput (MB/s) | ns / 64 B Record | Speedup |
|---|---:|---:|---:|
| `crc32c_sw` (slice-by-8) | 1,242.9 | 51.49 | 1.000× |
| `crc32c_hw` (`__crc32cd`, `AT_HWCAP`) | 4,664.62 | 13.72 | 3.753× |

![E2 CRC-32C software vs ARMv8 hardware speedup](analysis/figures/e2_crc32c_speedup.png)

### E3, F6 and E4: fault injection and a 10-minute soak

| Test | Environment | Trials | Result |
|---|---|---:|---|
| `F1` `SIGKILL` crash | Pi 5 microSD (`ext4`) | 100 | Passed (569.892 s) |
| `F2` Synthetic torn tail | Pi 5 `tmpfs` | 50 | Passed (1.517 s) |
| `F3` Record flips & `zero_hole` | Pi 5 `tmpfs` | 50 | Passed (0.901 s) |
| `F3b` Header bit flips | Pi 5 `tmpfs` | 20 | Passed (0.392 s) |
| `F4` Rotation & retention | Pi 5 microSD (`ext4`) | 5 | Passed (53.917 s) |
| `F5` Burst overload (`SIGSTOP`) | Pi 5 microSD (`ext4`) | 5 | Passed (15.001 s) |
| `F6` `dm-flakey` (`batch100` / `odirect`) | CI `ext4` (`76b5001`, run 50705863922) | 10 each | 0 pre-drop lost, 0 dups, 0 bad |
| `F6` `dm-flakey` (`none` / `naive`) | CI `ext4` (`76b5001`, run 50705863922) | 10 each | 153,640 / 136,653 lost |
| `E4` 600 s soak (`10k ev/s`, `stress-ng` 2–3) | Pi 5 microSD (`ext4`) | 1 | 6,000,000 committed, 0 drops, 0 ovf, `60.8/113.2/121.6 ms`, 4,164,999 retained |

![E3 resilience and E4 soak results](analysis/figures/e3_e4_resilience_soak.png)

The soak committed 6,000,000 records. Recovery found 4,164,999 consecutive records because the writer keeps only the latest 16 segments.

### Where the tests ran and what they wrote

- The Raspberry Pi 5 ran the storage benchmarks on microSD with ext4. E2, F2, F3 and F3b used RAM. F6 ran on GitHub Actions with ext4 and `dm-flakey`.
- The current Pi reports its card as SD128 (127.83 GB). The archived measurements don’t identify the original card model.
- The recorder wrote ~1,466,359,680 B of log data, under the 2.00 GB cap. Of that, 1,019,214,720 B was measured. Another 445,944,960 B is a lower bound rebuilt from the E3 logs, and ~1,200,000 B is an estimate for the `fsync-batch1` run that timed out.
- The card received 3,361,705,984 B during the tests, according to `/sys/block/mmcblk0/stat`. The whole session came to 3,363,893,248 B, under the 5.00 GB limit.

---

## Reproduction

```bash
# Draw all 4 plots from results/plot_data.json
pip install -r analysis/requirements.txt
python3 analysis/plot_graphs.py

# Regenerate the fuzz seeds and docs/format.md (uses /dev/shm)
python3 scripts/gen_fuzz_corpus.py --build-dir build --out-dir fuzz/corpus
python3 scripts/gen_format_doc.py --build-dir build --out docs/format.md

# Fuzz for 60 s (x86_64 with clang)
make fuzz-smoke
```

To analyze your own campaign, replace the example paths below. Omit `--f6-log` if you have no F6 trials. Missing inputs and empty reports fail before the tools replace existing output.

```bash
python3 analysis/analyze_results.py --raw-dir my-logs --f6-log my-f6.log \
  --out-csv my-results.csv --out-plot-data my-plots.json
python3 analysis/plot_graphs.py --plot-data my-plots.json --out-dir my-figures
```

New reports use the column names in `results/eval_summary_v2.csv`. Choose separate output files for the CSV and JSON. The analyzer refuses to write over its own inputs. It finishes both reports before replacing either file.

The CSV labels RAM and card storage separately. An E1 group with different storage labels is marked `mixed`. Missing storage metadata is `unknown`. E4 labels use the requested duration and recorded stress command.

For E1, `trials` counts all attempts. A `partial` row includes the writes from failed attempts, with log bytes estimated and card writes added where known. Only completed attempts count towards the performance numbers. You can pass a subset of the F6 trials. The analyzer rejects failed trials, duplicates and unknown modes.

The original inputs are in `blackbox-v1-evidence.zip` on the [v1.0.5 release page](https://github.com/Harsh-741-hash/blackbox-flight-recorder/releases/tag/v1.0.5). Unpack it and pass `--raw-dir evidence/phase5_raw --f6-log evidence/f6_run_50705863922.log --v1-evidence`. Use `--v1-evidence` only with these files. It rebuilds `results/eval_summary.csv` byte for byte, and `--labeled-csv` writes the relabeled copy. For mixed histogram overflows the plot shows the median when the middle sample or samples are known. A hatched bar shows a lower bound when they aren’t.

---

## Limitations

- The demo GIF was recorded in RAM. E1, E1b, E4, F1, F4 and F5 ran on the Pi 5's microSD card.
- The latency histogram stops at 2^32 ns, or 4,294.967 ms. `fsync-batch64` and `odirect-10ms` went past it, so some of their percentiles are only lower bounds.
- Linux only sees writes sent to the card. The card's own garbage collection and wear levelling are invisible, so the wear percentages are rough.
- Nobody has pulled the power during a test. `dm-flakey` checks that the recorder syncs at the right time. It cannot show what a microSD card does with its own cache.
- libFuzzer runs the single-segment scanner under ASan/UBSan in CI; coverage saturates within seconds. Directory-level recovery is covered by integration tests and simfs.
- The recorder does not claim compliance with DO-178, ISO 26262 or any EDR standard.

---

## Documentation

- [docs/architecture.md](docs/architecture.md): How one record moves from the producer to disk
- [docs/design-decisions.md](docs/design-decisions.md): Why the recorder works this way
- [docs/format.md](docs/format.md): The log format, byte by byte, with real hexdumps
- [docs/technical-faq.md](docs/technical-faq.md): Questions about replay, slow storage and test coverage
- [CHANGELOG.md](CHANGELOG.md): What changed in each release
- [results/eval_summary_v2.csv](results/eval_summary_v2.csv) · [results/plot_data.json](results/plot_data.json): The measured data

---

## License

MIT License, see [LICENSE](LICENSE). Copyright (c) 2026 Harsh Sharma.

My other projects: [mini_rtos](https://github.com/Harsh-741-hash/mini_rtos), [qnx-telemetry-pipeline](https://github.com/Harsh-741-hash/qnx-telemetry-pipeline), [can-bus-intrusion-detector](https://github.com/Harsh-741-hash/can-bus-intrusion-detector)
