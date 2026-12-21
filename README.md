# blackbox-flight-recorder

[![CI](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml/badge.svg)](https://github.com/Harsh-741-hash/blackbox-flight-recorder/actions/workflows/ci.yml)

Crash-safe, high-rate telemetry recorder in pure **C11** for Linux and Raspberry Pi 5.

This recorder follows the same general idea as automotive or aviation event data recorders: continuously capture sensor state into durable, integrity-checked storage so the final moments before a crash can be reconstructed reliably. It is a portfolio systems-engineering project and makes **no claim of aviation certification, automotive certification, functional safety compliance, or standards compliance**.

![Demo of crash recovery, live telemetry, and CRC fault detection](docs/demo.gif)

*Real Raspberry Pi 5 recording (`tmpfs`): live 3-pane `tmux` dashboard showing `bb_producer` telemetry, `bb_writer` commits, an actual `SIGKILL` and restart, recovery of `55,000` records with zero permanent loss, and detection of a deliberately injected bit flip.*

---

## Key Takeaways (At a Glance)

- **Throughput & durability (`E1`, Pi 5 microSD `ext4`, `50,000 ev/s` offered):** `fdatasync-batch (100 ms)` committed `49,944.3 ev/s` with `0` drops, `71.3 / 121.6 / 142.6 ms` durable commit latency (in range), and `1.071×` block-layer write amplification.
- **Hardware CRC-32C (`E2`, Pi 5 RAM, CPU 0):** ARMv8 `__crc32cd` reached `4,664.62 MB/s` (`13.72 ns/rec`) vs `1,242.9 MB/s` (`51.49 ns/rec`) in software — **`3.753×` speedup** (`parity=True`).
- **Sync-discipline testing (`F6`, CI `ext4` `dm-flakey` `drop_writes`, 40 trials):** `batch100` and `odirect` lost **`0`** pre-drop acknowledged records; `none` lost `153,640` and `naive` lost `136,653`.
- **10-minute stress soak (`E4`, Pi 5, `stress-ng` cores 2–3):** `6,000,000` committed records, `0` drops, `0` histogram overflows, `1.363×` block-layer amp, `4,164,999` retained contiguous records (16-segment retention).
- **Fuzzing (`x86_64` CI, `clang` libFuzzer + ASan/UBSan):** `5,801,564` executions in `61 s` at commit `a83d8b3` (CI run `50771562235`), zero reported sanitizer defects.

*(Badge note: while the repository remains private, GitHub Actions badges require authentication to render externally. Confirm public badge rendering after publication.)*

---

## Architecture & Guarantees

```mermaid
flowchart LR
    P["bb_producer (C11)\nCore 0 | CLOCK_MONOTONIC\nshm_unlink + O_CREAT|O_EXCL"] -->|"lock-free SPSC push\n(acquire/release)"| R["POSIX SHM Ring\n--name /bb_ring\n65,536 x 64 B (4 MiB)"]
    R -->|"peek batch\n(tail advances per mode)"| W["bb_writer (C11)\nCore 1 | --seg-bytes\nnone | fdatasync-batch |\nfsync-every | odirect"]
    W -->|"fdatasync(seg_N), close,\nO_CREAT|O_EXCL seg N+1, fsync(dir_fd)"| D["WAL Segments\nbb_seg_000001.wal ...\n(64 B hdr, CRC-32C)"]
    W -.->|"F6 oracle:\nsynced_seq=N"| O["Sidecar Oracle\n(separate FS)"]
    D -->|"STRICT / --crash-tolerant\n/ --repair"| V["bb_recover (C11)\nJSON + --dump-last"]
```

- **Exact durability modes** (verified against `src/wal_io.c`; see [docs/architecture.md](docs/architecture.md)):

| Mode (CLI Name) | Underlying Sync Syscall | SHM `tail` Advances | Role |
|---|---|---|---|
| `none` | None on append; `fdatasync()` on seal only | After `write()` | Control (write-return only, not durable on power loss) |
| `fdatasync-batch` | Periodic `fdatasync()` every `--sync-ms` | After `write()` *(rolled back if immediate due sync fails)* | Balanced durability/throughput |
| `fsync-every` | **`fdatasync()` after every batch** *(not `fsync()`)* | After `write()` + `fdatasync()` | Per-batch data sync (high ext4 write amp) |
| `odirect` | `4096 B` aligned `O_DIRECT` + `PAD` + `fdatasync()` | **Only after** `write()` + `fdatasync()` | Bypasses page cache; strictly append-only |
| `naive` *(baseline)* | `fwrite()` + `fflush()` only | After `fwrite()` + `fflush()` | Deliberately weak reference, **not** a competitor |

*SHM `tail` advancement, `fdatasync()` completion, durable acknowledgement, and recovery are distinct stages. `O_DIRECT` alone does not guarantee persistence across power loss, and at-least-once replay is not exactly-once delivery. CRC-32C detects accidental corruption; it does not defend against deliberate adversarial modification.*

---

## Quickstart (Fresh Linux Checkout)

### Dependencies

| Goal | Required Packages |
|---|---|
| Minimum recorder build | `gcc`, `make` (Linux `x86_64` or `aarch64`) |
| Complete C test suite | `gcc`, `make` |
| Full `pytest` suite (incl. demo tests) | `python3`, `python3-pytest`, `strace`, **`tmux`**, **`asciinema`** |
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
  wait "$W_PID"
  ./build/bb_recover --dir "$WAL_DIR" --strict --dump-last 5 --json
'
```

### Run the 3-Pane Terminal Demo

```bash
bash scripts/demo.sh
```

---

## Measured Results

All numbers are traceable to [results/eval_summary.csv](results/eval_summary.csv), sanitized [results/plot_data.json](results/plot_data.json), and verified CI logs.

### E1 — Durability vs. Throughput, Latency & Write Amplification

*3 repeats/mode on Raspberry Pi 5 microSD (`ext4`), `50,000 ev/s` offered. Histogram ceiling is `2^32 ns` (`4,294.967 ms`). Overflow-censored percentiles are reported as `≥4,294.967 ms` (never as exact `max_ns` fallbacks). `none` reports write-return only; `naive` reports `fflush()`-return only.*

| Mode | Latency Kind | Committed (ev/s) | Drops | p50 / p99 / p99.9 (ms) | Max (ms) | Block Amp |
|---|---|---:|---:|---|---:|---:|
| `none` | write-return only | 48,373.7 | 0 | 0.557 / 285.213 / 381.195 | 389.519 | 1.004× |
| `fdatasync-100ms` | durable commit | 49,944.3 | 0 | 71.303 / 121.635 / 142.606 | 152.439 | 1.071× |
| `fdatasync-10ms` | durable commit | 49,969.4 | 0 | 14.156 / 26.214 / 35.652 | 49.797 | 1.466× |
| `fsync-batch64` | durable commit | 13,996.8 | 883,237 | ≥4,294.967 / ≥4,294.967 / ≥4,294.967 *(3/3 ovf)* | 4,739.417 | 8.967× |
| `fsync-batch1` | *(timeout)* | — | — | *(60 s timeout, incomplete trial)* | — | ~255.4× *(est.)* |
| `odirect-10ms` | durable commit | 15,075.3 | 850,787 | 4,160.750 *(2/3 in-range)* / ≥4,294.967 / ≥4,294.967 | 4,678.368 | 7.988× |
| `naive` *(baseline)* | `fflush()`-return | 49,997.8 | 0 | 0.557 / 1.016 / 1.114 | 1.125 | 1.003× |

*Overflow counts in E1: `fsync-batch64` = `365,296` samples (3/3 runs); `odirect-10ms` = `228,858` samples (3/3 runs); all other modes = `0`. Seal `fdatasync` median spike: `none` `378.958 ms`, `fdatasync-100ms` `8.232 ms`, `fdatasync-10ms` `4.770 ms`, `fsync-batch64`/`odirect-10ms` `0.002 ms`.*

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
| `F1` `SIGKILL` crash | Pi 5 microSD (`ext4`) | 100 | Passed (`569.892 s`) |
| `F2` Synthetic torn tail | Pi 5 `tmpfs` | 50 | Passed (`1.517 s`) |
| `F3` Record flips & `zero_hole` | Pi 5 `tmpfs` | 50 | Passed (`0.901 s`) |
| `F3b` Header bit flips | Pi 5 `tmpfs` | 20 | Passed (`0.392 s`) |
| `F4` Rotation & retention | Pi 5 microSD (`ext4`) | 5 | Passed (`53.917 s`) |
| `F5` Burst overload (`SIGSTOP`) | Pi 5 microSD (`ext4`) | 5 | Passed (`15.001 s`) |
| `F6` `dm-flakey` (`batch100` / `odirect`) | CI `ext4` (`76b5001`, run `50705863922`) | 10 each | **0** pre-drop lost, 0 dups, 0 bad |
| `F6` `dm-flakey` (`none` / `naive`) | CI `ext4` (`76b5001`, run `50705863922`) | 10 each | **153,640** / **136,653** lost |
| `E4` `600 s` soak (`10k ev/s`, `stress-ng` 2–3) | Pi 5 microSD (`ext4`) | 1 | `6,000,000` committed, `0` drops, `0` ovf, `60.8/113.2/121.6 ms`, `4,164,999` retained |

![E3 resilience and E4 soak results](analysis/figures/e3_e4_resilience_soak.png)

### Benchmark Provenance & Write-Budget Accounting
- **Platform:** Raspberry Pi 5 (`aarch64`, microSD `ext4` for `E1`/`E1b`/`E4`/`F1`/`F4`/`F5`; RAM/`tmpfs` for `E2`/`F2`/`F3`/`F3b`); GitHub Actions `ubuntu-latest` (`ext4` `dm-flakey` `drop_writes`, commit `76b5001`, run `50705863922`) for `F6`.
- **Logical writes:** `1,019,214,720 B` directly measured + `445,944,960 B` reconstructed E3 lower bound + `~1,200,000 B` estimated (`fsync-batch1` `r0`) = `~1,466,359,680 B` (below `2.00 GB` cap).
- **Block-layer writes (`/sys/block/mmcblk0/stat`):** `3,361,705,984 B` campaign total (`3,363,893,248 B` full-session delta; below `5.00 GB` abort guard).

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

*(Advanced: regenerate CSV + `plot_data.json` from private raw logs via `python3 analysis/analyze_results.py --raw-dir <dir> --f6-log <log> --out-plot-data results/plot_data.json`.)*

---

## Measurement Limitations & Known Caveats

- **RAM demo vs card benchmarks:** `docs/demo.gif` runs in `tmpfs`; `E1`/`E1b`/`E4`/`F1`/`F4`/`F5` ran on Pi 5 microSD `ext4`.
- **Histogram ceiling:** The `2^32 ns` (`4,294.967 ms`) histogram overflows for multi-second stalls (`fsync-batch64`, `odirect-10ms`). Censored quantiles are never shown as exact percentiles.
- **Short rate ramp:** `E1b` (`2 s`) measures short bursts, not indefinitely sustained throughput.
- **Approved `fsync-batch1` deviation:** `r0` hit the `60 s` timeout (`~1.2 MB` logical est. / `306,475,008 B` block); remaining repetitions were skipped under budget protection.
- **Block-layer vs NAND/FTL:** `/sys/block/mmcblk0/stat` excludes internal microSD FTL garbage collection and wear leveling; `40 TB` TBW percentages are illustrative only.
- **No physical power-cut testing:** `dm-flakey` tests Linux block-layer sync discipline, not volatile microSD caches or hardware write reordering.
- **Fuzzing scope:** `5,801,564` libFuzzer runs (`61 s`, `a83d8b3`, CI run `50771562235`) exercise `bb_recover_scan_ex()`; directory-level recovery and repair are covered by integration tests and `simfs`. It does not prove exhaustive correctness.
- **No certification:** Does not claim compliance with DO-178, ISO 26262, or any EDR standard.

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — Data flow, 9-stage event lifecycle, exact rotation sequence, and durability matrix.
- [docs/design-decisions.md](docs/design-decisions.md) — Engineering trade-offs, histogram limits, and rejected alternatives.
- [docs/format.md](docs/format.md) — Script-generated WAL binary format walkthrough with real hexdumps.
- [docs/interview.md](docs/interview.md) — 12 concise engineering Q&A grounded in actual measurements.
- [CHANGELOG.md](CHANGELOG.md) — Unreleased `v1.0` candidate release notes.
- [results/eval_summary.csv](results/eval_summary.csv) · [results/plot_data.json](results/plot_data.json) — Machine-readable summaries and plot dataset.

---

## License

MIT License — see [LICENSE](LICENSE). Copyright (c) 2026 Harsh Sharma.
