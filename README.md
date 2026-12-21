# blackbox-flight-recorder

[![CI](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml/badge.svg)](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml)

What survives if the process writing your telemetry dies halfway through a batch?

This Linux recorder splits capture and storage between two C11 processes. The producer keeps filling a shared-memory ring while the writer restarts. The writer can replay records still in the ring, and the recovery tool checks the log one 64-byte record at a time.

![Demo of crash recovery, live telemetry, and CRC fault detection](docs/demo.gif)

The demo kills the writer with `SIGKILL` on a Raspberry Pi 5, restarts it, and recovers all 55,000 records. Then it flips a bit to show how the CRC check catches damage. The demo runs in RAM. A power cut would also erase the ring.

On the Pi’s microSD card, syncing every 100 ms kept up with a requested 50,000 events/s and dropped nothing. Across three runs the median throughput was 49,944 events/s and the median p99 was 121.6 ms. [Compare the other modes](#measured-results) before picking a sync interval.

This is an experimental recorder for Linux. It has no aviation or automotive safety certification.

## Architecture & Guarantees

```mermaid
flowchart LR
    P["bb_producer (C11)\nCore 0 | CLOCK_MONOTONIC\nshm_unlink + O_CREAT|O_EXCL"] -->|"lock-free SPSC push\n(acquire/release)"| R["POSIX SHM Ring\n--name /bb_ring\n65,536 x 64 B (4 MiB)"]
    R -->|"peek batch\n(tail advances per mode)"| W["bb_writer (C11)\nCore 1 | --seg-bytes\nnone | fdatasync-batch |\nfsync-every | odirect"]
    W -->|"fdatasync(seg_N), close,\nO_CREAT|O_EXCL seg N+1, fsync(dir_fd)"| D["WAL Segments\nbb_seg_000001.wal ...\n(64 B hdr, CRC-32C)"]
    W -.->|"F6 oracle:\nsynced_seq=N"| O["Sidecar Oracle\n(separate FS)"]
    D -->|"STRICT / --crash-tolerant\n/ --repair"| V["bb_recover (C11)\nJSON + --dump-last"]
```

The writer advances `tail` when the producer can reuse a slot. [When that happens](docs/architecture.md) depends on the mode.

| Mode (CLI Name) | Underlying Sync Syscall | SHM `tail` Advances | Role |
|---|---|---|---|
| `none` | None on append; `fdatasync()` on seal only | After `write()` | Control (write-return only, not durable on power loss) |
| `fdatasync-batch` | Periodic `fdatasync()` every `--sync-ms` | After `write()` and any sync due on this append succeeds | Balanced durability/throughput |
| `fsync-every` | **`fdatasync()` after every batch** *(not `fsync()`)* | After `write()` + `fdatasync()` | Per-batch data sync (high ext4 write amp) |
| `odirect` | 4096 B aligned `O_DIRECT` + `PAD` + `fdatasync()` | **Only after** `write()` + `fdatasync()` | Bypasses page cache; strictly append-only |
| `naive` *(baseline)* | `fwrite()` + `fflush()` only | After `fwrite()` + `fflush()` | Buffered I/O baseline |

*SHM `tail` advancement, `fdatasync()` completion, durable acknowledgement, and recovery are distinct stages. `O_DIRECT` alone does not guarantee persistence across power loss, and at-least-once replay is not exactly-once delivery. CRC-32C detects accidental corruption; it does not defend against deliberate adversarial modification.*

---

## Quickstart (Fresh Linux Checkout)

### Dependencies

| Goal | Required Packages |
|---|---|
| Minimum recorder build | `gcc`, `make` (Linux `x86_64` or `aarch64`) |
| Complete C test suite | `gcc`, `make` |
| Full `pytest` suite (incl. demo tests) | `python3`, `python3-pytest`, `strace`, **`tmux`**, **`asciinema`**, plus the plotting dependencies below |
| Clean-checkout plotting | `python3`, `matplotlib`, `numpy` (`analysis/requirements.txt`) |
| Doc / corpus regeneration | `python3` + compiled `build/` binaries |
| Optional `x86_64` fuzz smoke test | `clang` (libFuzzer + ASan/UBSan; Pi builds stay `gcc`-only) |

### Build & Run Tests

```bash
make && make test
pytest -q
make sanitizers        # ASan/UBSan + TSan/UBSan (on ARM64, may need vm.mmap_rnd_bits=28)
make chaos-smoke       # F1–F5 smoke tests in RAM (/dev/shm)
```

### Run the C and Python suites in RAM on a Raspberry Pi

On Raspberry Pi OS or Debian, run this from the repository root.

```bash
bash scripts/test_ram.sh
```

Install the compiler, build tools, Python, pytest, strace, tmux and asciinema listed above first. The script needs an executable `tmpfs` at `/tmp`, shared memory at `/dev/shm` and internet access. If pip is missing, it downloads Debian’s `python3-pip-whl` package and extracts it without sudo.

The script copies the sources into RAM, installs the plotting dependencies there, rebuilds the recorder and runs `make test` and pytest. Any skipped test fails the run. It removes the temporary directory on exit, so each run downloads fresh wheels and leaves system Python unchanged. Run sanitizers and chaos smoke tests separately with the commands above.

### Safe Single-Shell RAM-Backed Example (`/dev/shm`)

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

### Run the 3-Pane Terminal Demo

```bash
bash scripts/demo.sh
```

---

## Measured Results

These tables describe the original benchmark campaign. The [summary CSV](results/eval_summary.csv) and [plot data](results/plot_data.json) stay fixed so you can reproduce the figures. [A second CSV](results/eval_summary_v2.csv) has the same values with clearer labels. Its byte columns are totals across trials, and `lost_acked` holds the F6 losses. [Later CI runs](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml) repeat the fault tests on fresh runners. Their loss counts can vary.

The highest estimated write amplification came from the slowest E1 workload. Syncing after every record timed out at 5,000 events/s. In 60 seconds the block device reported about 306 MB written for an estimated 1.2 MB of log data. The remaining single-record trials were skipped to conserve the card’s write budget.

### E1 — Durability vs. Throughput, Latency & Write Amplification

The completed modes ran at a target of 50,000 events/s. Rates are medians across three runs. Drops are totals. Each E1 run lasted 10 s. The histogram stops at 4,294.967 ms, so ≥ marks a lower bound. For `none` and `naive` the latency ends when the write or flush returns, before durability is guaranteed.

Latency is measured from the producer timestamp, so it includes time queued in the ring. In the modes that could not keep up, most of the multi-second p50 is time spent waiting in the ring.

| Mode | Latency Kind | Committed (ev/s) | Drops | p50 / p99 / p99.9 (ms) | Max (ms) | Block Amp |
|---|---|---:|---:|---|---:|---:|
| `none` | write-return only | 48,373.7 | 0 | 0.557 / 285.213 / 381.195 | 389.519 | 1.004× |
| `fdatasync-100ms` | durable commit | 49,944.3 | 0 | 71.303 / 121.635 / 142.606 | 152.439 | 1.071× |
| `fdatasync-10ms` | durable commit | 49,969.4 | 0 | 14.156 / 26.214 / 35.652 | 49.797 | 1.466× |
| `fsync-batch64` | durable commit | 13,996.8 | 883,237 | ≥4,294.967 / ≥4,294.967 / ≥4,294.967 *(3/3 ovf)* | 4,739.417 | 8.967× |
| `fsync-batch1` | *(timeout)* | — | — | *(60 s timeout, incomplete trial)* | — | ~255.4× *(est.)* |
| `odirect-10ms` | durable commit | 15,075.3 | 850,787 | 4,160.750 *(2/3 in-range)* / ≥4,294.967 / ≥4,294.967 | 4,678.368 | 7.988× |
| `naive` *(baseline)* | `fflush()`-return | 49,997.8 | 0 | 0.557 / 1.016 / 1.114 | 1.125 | 1.003× |

*Overflow counts in E1: `fsync-batch64` = 365,296 samples (3/3 runs); `odirect-10ms` = 228,858 samples (3/3 runs); all other modes = 0. Seal `fdatasync` median spike: `none` 378.958 ms, `fdatasync-100ms` 8.232 ms, `fdatasync-10ms` 4.770 ms, `fsync-batch64`/`odirect-10ms` 0.002 ms.*

![E1 throughput and latency comparison](analysis/figures/e1_throughput_latency.png)

### E1b — Short 2-Second Rate Ramp

*2-second short burst workload — **not** proof of indefinitely sustained throughput.*

| Mode | Offered (ev/s) | Enqueued (ev/s) | Committed (ev/s) | Drops | Block Amp |
|---|---:|---:|---:|---:|---:|
| `none` | 200,000 | 195,560.0 | 178,851.9 | 8,880 | 1.004× |
| `fdatasync-100ms` | 200,000 | 200,000.0 | 196,497.7 | 0 | 1.017× |
| `fdatasync-10ms` | 200,000 | 200,000.0 | 199,242.7 | 0 | 1.093× |
| `fsync-batch64` | 200,000 | 47,008.0 | 14,038.1 | 305,984 | 8.922× |
| `odirect-10ms` | 200,000 | 47,967.5 | 15,026.0 | 304,065 | 7.009× |

![E1b offered-rate ramp](analysis/figures/e1b_rate_ramp.png)

### E2 — CRC-32C Software LUT vs. ARMv8 Hardware

*Pi 5 CPU 0, 10M × 64 B records in RAM (`checksum=0xA0FBA3B4`, `parity=True`).*

| Implementation | Throughput (MB/s) | ns / 64 B Record | Speedup |
|---|---:|---:|---:|
| `crc32c_sw` (slice-by-8) | 1,242.9 | 51.49 | 1.000× |
| `crc32c_hw` (`__crc32cd`, `AT_HWCAP`) | 4,664.62 | 13.72 | **3.753×** |

![E2 CRC-32C software vs ARMv8 hardware speedup](analysis/figures/e2_crc32c_speedup.png)

### E3, F6 & E4 — Fault Injection & 10-Minute Stress Soak

| Test | Environment | Trials | Result |
|---|---|---:|---|
| `F1` `SIGKILL` crash | Pi 5 microSD (`ext4`) | 100 | Passed (569.892 s) |
| `F2` Synthetic torn tail | Pi 5 `tmpfs` | 50 | Passed (1.517 s) |
| `F3` Record flips & `zero_hole` | Pi 5 `tmpfs` | 50 | Passed (0.901 s) |
| `F3b` Header bit flips | Pi 5 `tmpfs` | 20 | Passed (0.392 s) |
| `F4` Rotation & retention | Pi 5 microSD (`ext4`) | 5 | Passed (53.917 s) |
| `F5` Burst overload (`SIGSTOP`) | Pi 5 microSD (`ext4`) | 5 | Passed (15.001 s) |
| `F6` `dm-flakey` (`batch100` / `odirect`) | CI `ext4` (`76b5001`, run 50705863922) | 10 each | **0** pre-drop lost, 0 dups, 0 bad |
| `F6` `dm-flakey` (`none` / `naive`) | CI `ext4` (`76b5001`, run 50705863922) | 10 each | **153,640** / **136,653** lost |
| `E4` 600 s soak (`10k ev/s`, `stress-ng` 2–3) | Pi 5 microSD (`ext4`) | 1 | 6,000,000 committed, 0 drops, 0 ovf, `60.8/113.2/121.6 ms`, 4,164,999 retained |

![E3 resilience and E4 soak results](analysis/figures/e3_e4_resilience_soak.png)

The soak committed 6,000,000 records. Recovery found 4,164,999 consecutive records because the writer keeps only the latest 16 segments. Older segments had rotated out.

### Benchmark Provenance & Write-Budget Accounting
- The Raspberry Pi 5 ran the storage benchmarks on microSD with ext4. E2, F2, F3 and F3b used RAM. F6 ran on GitHub Actions with ext4 and `dm-flakey`.
- The current Pi reports its card as SD128 (127.83 GB). The archived measurements don’t identify the original card model.
- **Logical writes:** 1,019,214,720 B directly measured + 445,944,960 B reconstructed E3 lower bound + `~1,200,000 B` estimated (`fsync-batch1` `r0`) = `~1,466,359,680 B` (below 2.00 GB cap).
- **Block-layer writes (`/sys/block/mmcblk0/stat`):** 3,361,705,984 B campaign total (3,363,893,248 B full-session delta; below 5.00 GB abort guard).

---

## Reproduction

```bash
# Regenerate all 4 plots directly from tracked results/plot_data.json (clean checkout)
pip install -r analysis/requirements.txt
python3 analysis/plot_graphs.py

# Regenerate fuzz corpus seeds and docs/format.md from compiled binaries (uses /dev/shm)
python3 scripts/gen_fuzz_corpus.py --build-dir build --out-dir fuzz/corpus
python3 scripts/gen_format_doc.py --build-dir build --out docs/format.md

# Run the x86_64 clang libFuzzer smoke test (60 s)
make fuzz-smoke
```

To analyze your own campaign, replace the example paths below. Omit `--f6-log` if you have no F6 trials. Missing inputs and empty reports fail before the tools replace existing output.

```bash
python3 analysis/analyze_results.py --raw-dir my-logs --f6-log my-f6.log \
  --out-csv my-results.csv --out-plot-data my-plots.json
python3 analysis/plot_graphs.py --plot-data my-plots.json --out-dir my-figures
```

New reports use the column names in `results/eval_summary_v2.csv`. Choose separate output files for the CSV and JSON. The analyzer checks for aliases with input files and stages both reports before replacing each file atomically.

The CSV labels RAM and card storage separately. An E1 group with different storage labels is marked `mixed`. Missing storage metadata is `unknown`. E4 labels use the requested duration and recorded stress command.

For E1, `trials` counts all attempts. A `partial` row includes estimated logical writes and known block writes from failed attempts. Only completed attempts contribute to performance statistics. F6 accepts subsets of the campaign but rejects failed trials, duplicate identities and unknown modes.

Use `--v1-evidence` only with the original archived inputs. It rebuilds `results/eval_summary.csv` byte for byte, and `--labeled-csv` writes the relabeled copy. For mixed histogram overflows the plot shows the median when the middle sample or samples are known. A hatched bar shows a lower bound when they aren’t.

---

## Measurement Limitations & Known Caveats

- **RAM demo vs card benchmarks:** `docs/demo.gif` runs in `tmpfs`; `E1`/`E1b`/`E4`/`F1`/`F4`/`F5` ran on Pi 5 microSD `ext4`.
- **Histogram ceiling:** The `2^32 ns` (4,294.967 ms) histogram overflows for multi-second stalls (`fsync-batch64`, `odirect-10ms`). Censored quantiles are never shown as exact percentiles.
- **Short rate ramp:** `E1b` (2 s) measures short bursts, not indefinitely sustained throughput.
- **Block-layer vs NAND/FTL:** `/sys/block/mmcblk0/stat` excludes internal microSD FTL garbage collection and wear leveling; 40 TB TBW percentages are illustrative only.
- **No physical power-cut testing:** `dm-flakey` tests Linux block-layer sync discipline, not volatile microSD caches or hardware write reordering.
- **Fuzzing scope:** libFuzzer runs the single-segment scanner under ASan/UBSan in CI; coverage saturates within seconds. Directory-level recovery is covered by integration tests and simfs.
- **No certification:** Does not claim compliance with DO-178, ISO 26262, or any EDR standard.

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — Data flow, 9-stage event lifecycle, exact rotation sequence, and durability matrix.
- [docs/design-decisions.md](docs/design-decisions.md) — Engineering trade-offs, histogram limits, and rejected alternatives.
- [docs/format.md](docs/format.md) — Script-generated WAL binary format walkthrough with real hexdumps.
- [docs/technical-faq.md](docs/technical-faq.md) — Answers about replay, storage stalls and test coverage.
- [CHANGELOG.md](CHANGELOG.md) — Release history and fixes.
- [results/eval_summary.csv](results/eval_summary.csv) · [results/plot_data.json](results/plot_data.json) — Machine-readable summaries and plot dataset.

---

## License

MIT License — see [LICENSE](LICENSE). Copyright (c) 2026 Harsh Sharma.
