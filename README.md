# blackbox-flight-recorder

Crash-safe, high-rate telemetry recorder in pure **C11** for Linux and Raspberry Pi 5.

This recorder follows the same general idea as automotive or aviation event data recorders: continuously capture sensor state into durable, integrity-checked storage so the final moments before a crash can be reconstructed reliably. It is a portfolio systems-engineering project and makes **no claim of aviation certification, automotive certification, functional safety compliance, or standards compliance**.

![Demo of crash recovery, live telemetry, and CRC fault detection](docs/demo.gif)

*Real Raspberry Pi 5 recording (`tmpfs`): live 3-pane `tmux` dashboard showing `bb_producer` telemetry, `bb_writer` commits, an actual `SIGKILL` and restart, recovery of all `55,000` records with zero permanent loss, and detection of a deliberately injected bit flip.*

> **CI note:** The repository is currently private, so external GitHub Actions badges are not publicly viewable yet. Automated dual-architecture CI (`ubuntu-latest` x86-64 and `ubuntu-24.04-arm` ARM64) runs GCC strict builds, C test suites, `pytest`, demo tests, `simfs` crash simulation, ASan/UBSan, TSan, `dm-flakey` F6 probes/trials, and a 60 s `clang` libFuzzer smoke test.

---

## Key Engineering Capabilities

- **C11 implementation** compiled cleanly with `-std=c11 -Wall -Wextra -Werror -O2` and `gcc -fanalyzer`.
- **POSIX shared memory** (`shm_open` / `mmap`) lock-free SPSC ring (`65,536 × 64 B` = `4 MiB`) with cache-line padding and `acquire`/`release` memory ordering.
- **Compile-time layout safety** via `_Static_assert` (`sizeof == 64`, `ATOMIC_LLONG_LOCK_FREE == 2`, exact field offsets).
- **CRC-32C integrity checking** (Castagnoli) with runtime ARMv8 `__crc32cd` dispatch via `getauxval(AT_HWCAP)` and slice-by-8 software fallback.
- **Segmented append-only WAL** (`BBWAL001`) with fixed 64-byte segment headers (`boot_id`, `ring_epoch`, `prev_last_seq`, header CRC) and 64-byte telemetry records.
- **Multiple durability modes**: `none`, `fdatasync-batch`, `fsync-every`, `odirect` (aligned 4096 B writes with `BB_EVT_PAD` filler), plus an intentionally weak `naive` (`fwrite` + `fflush`) baseline.
- **Seal-before-rotate**: `fdatasync(seg_N)` + `fsync(dir_fd)` before creating segment `N+1`, and retention eviction only after new telemetry is synced.
- **Crash recovery & repair**: `STRICT` mode for sealed segments, `--crash-tolerant --repair` for unclean final segments (saving discarded tail bytes to `.wal.discarded`), and explicit duplicate/gap accounting.
- **Fault injection & verification**: `F1–F5` chaos harness, `F6` `dm-flakey` `drop_writes` trials with external oracle, `simfs` boundary crash simulator, ASan/UBSan/TSan, and LLVM libFuzzer recovery harness.

---

## Architecture

```mermaid
flowchart LR
    P["bb_producer (C11)\nCore 0 | CLOCK_MONOTONIC\nshm_unlink + O_CREAT|O_EXCL"] -->|"lock-free SPSC push\n(acquire/release)"| R["POSIX SHM Ring\n--name /bb_ring\n65,536 x 64 B (4 MiB)"]
    R -->|"peek batch\n(tail advances post-write)"| W["bb_writer (C11)\nCore 1 | --seg-bytes\nnone | fdatasync-batch |\nfsync-every | odirect"]
    W -->|"fdatasync(seg_N) +\nfsync(dir_fd) before seg N+1"| D["WAL Segments\nbb_seg_000001.wal ...\n(64 B hdr, CRC-32C)"]
    W -.->|"F6 oracle:\nsynced_seq=N"| O["Sidecar Oracle\n(separate FS)"]
    D -->|"STRICT / --crash-tolerant\n/ --repair"| V["bb_recover (C11)\nJSON + --dump-last"]
```

See [docs/architecture.md](docs/architecture.md) for process boundaries, memory ordering, epoch handoff, and recovery state transitions, and [docs/format.md](docs/format.md) for the script-generated binary format walkthrough with real hexdumps.

---

## Durability Modes

| Mode | Strategy | Seal on Rotate | Intended Role |
|---|---|---|---|
| `none` | Buffered `write()` only | Yes (`fdatasync`) | Control showing page-cache loss on write drops |
| `fdatasync-batch` | Buffered `write()` + periodic `fdatasync()` (`--sync-ms`) | Yes | Recommended durability/throughput balance |
| `fsync-every` | Buffered `write()` + `fsync()` per `--batch` | Yes | Strictest flush policy (high ext4 write amp) |
| `odirect` | `4096 B` aligned `O_DIRECT` + `PAD` filler + `fdatasync()` | Yes | Bypasses page cache; strictly append-only |
| `naive` *(baseline)* | `fwrite()` + `fflush()`, no CRC/sync/PAD/seal | No | Deliberately weak reference, **not** a competitor |

---

## Quickstart (Fresh Linux Checkout)

### Requirements

- Linux (`x86_64` or `aarch64`), `gcc`, `make`, `python3`, `python3-pytest`, `strace`
- Optional: `tmux` and `asciinema` (for `scripts/demo.sh` / demo tests), `clang` (for libFuzzer on `x86_64`), `matplotlib` and `numpy` (for `analysis/plot_graphs.py`)

### Build & Run Tests

```bash
make && make test
pytest -q
make sanitizers        # ASan/UBSan + TSan/UBSan (on ARM64, may need vm.mmap_rnd_bits=28)
make chaos-smoke       # F1–F5 smoke tests in RAM (/dev/shm)
```

### Safe RAM-Backed Run Example (`/dev/shm`)

```bash
mkdir -p /dev/shm/bb_wal_demo

# Terminal 1: start writer (drains /bb_demo_ring into /dev/shm/bb_wal_demo)
./build/bb_writer \
  --dir /dev/shm/bb_wal_demo \
  --name /bb_demo_ring \
  --mode fdatasync-batch \
  --sync-ms 100 \
  --seg-bytes 1048576

# Terminal 2: produce 50,000 telemetry records at 10,000 ev/s
./build/bb_producer \
  --name /bb_demo_ring \
  --rate 10000 \
  --count 50000 \
  --unlink-on-exit

# Verify and inspect the last 10 recovered records
./build/bb_recover --dir /dev/shm/bb_wal_demo --strict --dump-last 10 --json

# Clean up
rm -rf /dev/shm/bb_wal_demo
```

### Run the 3-Pane Terminal Demo

```bash
bash scripts/demo.sh
```

---

## Measured Results (Raspberry Pi 5 & CI)

All numbers below come directly from [results/eval_summary.csv](results/eval_summary.csv) and verified CI logs.

### E1 — Durability vs. Throughput, Latency & Write Amplification

*3 repeats per mode on Raspberry Pi 5 microSD (`ext4`), `50,000 ev/s` offered. Values are medians across repeats. `none` reports write-return latency only; `naive` reports `fflush()`-return latency only (neither is durable on power loss).*

| Mode | Latency Kind | Offered (ev/s) | Enqueued (ev/s) | Committed (ev/s) | Drops | p50 / p99 / p99.9 (ms) | Seal `fdatasync` (ms) | Block Write Amp |
|---|---|---:|---:|---:|---:|---|---:|---:|
| `none` | write-return only | 50,000.0 | 50,000.0 | 48,373.7 | 0 | 0.557 / 285.213 / 381.195 | 378.958 | 1.004× |
| `fdatasync-100ms` | durable commit | 50,000.0 | 50,000.0 | 49,944.3 | 0 | 71.303 / 121.635 / 142.606 | 8.232 | 1.071× |
| `fdatasync-10ms` | durable commit | 50,000.0 | 50,000.0 | 49,969.4 | 0 | 14.156 / 26.214 / 35.652 | 4.770 | 1.466× |
| `fsync-batch64` | durable commit | 50,000.0 | 20,563.8 | 13,996.8 | 883,237 | 4,733.321 / 4,733.321 / 4,733.321 | 0.002 | 8.967× |
| `fsync-batch1` | *(timeout)* | — | — | — | — | *(60 s timeout, incomplete trial)* | — | ~255.4× *(est.)* |
| `odirect-10ms` | durable commit | 50,000.0 | 21,625.5 | 15,075.3 | 850,787 | 4,160.750 / 4,625.685 / 4,625.685 | 0.002 | 7.988× |
| `naive` *(baseline)* | `fflush()`-return only | 50,000.0 | 50,000.0 | 49,997.8 | 0 | 0.557 / 1.016 / 1.114 | — | 1.003× |

> **Approved experimental deviation (`fsync-batch1`):** Trial `r0` hit the 60 s timeout with `~1.2 MB` estimated logical bytes (`du -sh`) and `306,475,008 B` measured block-layer writes (`~255.4×` estimate from an incomplete trial, not steady-state). Remaining `E1` repetitions (`r1`, `r2`) and `E1b` `fsync-batch1` ramp runs were intentionally skipped under the approved `5.00 GB` block-layer budget-protection guard.

![E1 throughput and latency comparison](analysis/figures/e1_throughput_latency.png)

### E1b — Short 2-Second Rate Ramp

*2-second short burst workload — **not** proof of indefinitely sustained throughput.*

| Mode | Offered (ev/s) | Enqueued (ev/s) | Committed (ev/s) | Drops | Block Write Amp |
|---|---:|---:|---:|---:|---:|
| `none` | 200,000 | 195,560.0 | 178,851.9 | 8,880 | 1.004× |
| `fdatasync-100ms` | 200,000 | 200,000.0 | 196,497.7 | 0 | 1.017× |
| `fdatasync-10ms` | 200,000 | 200,000.0 | 199,242.7 | 0 | 1.093× |
| `fsync-batch64` | 200,000 | 47,008.0 | 14,038.1 | 305,984 | 8.922× |
| `odirect-10ms` | 200,000 | 47,967.5 | 15,026.0 | 304,065 | 7.009× |

![E1b offered-rate ramp](analysis/figures/e1b_rate_ramp.png)

### E2 — CRC-32C Software LUT vs. ARMv8 Hardware

*Measured on Raspberry Pi 5 CPU 0 over 10M × 64 B records in RAM (`checksum=0xA0FBA3B4`, `parity=True`).*

| Implementation | Throughput (MB/s) | ns / 64 B Record | Speedup |
|---|---:|---:|---:|
| `crc32c_sw` (slice-by-8) | 1,242.9 | 51.49 | 1.000× |
| `crc32c_hw` (`__crc32cd`, `AT_HWCAP`) | 4,664.62 | 13.72 | **3.753×** |

![E2 CRC-32C software vs ARMv8 hardware speedup](analysis/figures/e2_crc32c_speedup.png)

### E3 & F6 — Fault-Injection & Sync-Discipline Results

| Test | Environment | Trials | Result |
|---|---|---:|---|
| `F1` Process crash (`SIGKILL`) | Pi 5 microSD (`ext4`) | 100 | Passed (`569.892 s`) |
| `F2` Synthetic torn tail | Pi 5 `tmpfs` | 50 | Passed (`1.517 s`) |
| `F3` Record bit flips & `zero_hole` | Pi 5 `tmpfs` | 50 | Passed (`0.901 s`) |
| `F3b` Segment header bit flips | Pi 5 `tmpfs` | 20 | Passed (`0.392 s`) |
| `F4` Rotation & retention eviction | Pi 5 microSD (`ext4`) | 5 | Passed (`53.917 s`) |
| `F5` Burst overload (`SIGSTOP` writer) | Pi 5 microSD (`ext4`) | 5 | Passed (`15.001 s`) |
| `F6` `dm-flakey` `drop_writes` (`batch100`) | Linux CI `ext4` (`76b5001`) | 10 | **0** pre-drop lost, 0 dups, 0 bad |
| `F6` `dm-flakey` `drop_writes` (`odirect`) | Linux CI `ext4` (`76b5001`) | 10 | **0** pre-drop lost, 0 dups, 0 bad |
| `F6` `dm-flakey` `drop_writes` (`none` control) | Linux CI `ext4` (`76b5001`) | 10 | **153,640** pre-drop lost |
| `F6` `dm-flakey` `drop_writes` (`naive` baseline) | Linux CI `ext4` (`76b5001`) | 10 | **136,653** pre-drop lost |

> **`F6` caveat:** `dm-flakey` drops writes at the Linux block layer; it does **not** model write reordering, torn 512 B sectors, or a microSD card's volatile internal cache. `F6` validates sync discipline, not physical microSD power-loss survival.

### E4 — 10-Minute Soak Under CPU Stress

*`600 s` at `10,000 ev/s` on Pi 5 microSD (`ext4`), `stress-ng` pinned to cores `2–3`.*

- **Committed:** `6,000,000` records (`9,999.9 ev/s`), **0** drops, **0** histogram overflows
- **Durable commit latency:** `60.817` / `113.246` / `121.635 ms` (p50 / p99 / p99.9)
- **Producer enqueue latency:** `58` / `108` / `184 ns` (max `21,311 ns`)
- **Thermals & clock:** `47.95 °C` start / `56.75 °C` peak / `55.1 °C` end; `scaling_governor`: `ondemand → ondemand`; `vcgencmd get_throttled`: `0x0 → 0x0`
- **Recovery & retention:** `bb_recover --strict` exited `0`; `4,164,999 / 6,000,000` contiguous records retained (default 16-segment retention window)
- **Writes:** `384,001,472 B` logical / `523,313,152 B` block-layer (`1.363×` amp; illustrative `0.001308%` of an assumed `40 TB` TBW rating at `1×` FTL)

![E3 resilience and E4 soak results](analysis/figures/e3_e4_resilience_soak.png)

### Campaign Write-Budget Accounting

- **Directly measured logical writes:** `1,019,214,720 B`
- **Reconstructed lower-bound logical (E3):** `445,944,960 B`
- **Incomplete-trial estimate (`fsync-batch1` `r0`):** `~1,200,000 B`
- **Combined estimated logical writes:** `~1,466,359,680 B` (below the `2.00 GB` logical cap)
- **Measured campaign block-layer writes:** `3,361,705,984 B` (below the `5.00 GB` abort guard)
- **Full-session `/sys/block/mmcblk0/stat` delta:** `3,363,893,248 B`

Block-layer writes exclude the microSD controller's internal FTL amplification (garbage collection and wear leveling) and are **not** actual NAND flash writes.

---

## Testing & Verification Methodology

- **Unit & stress tests (`tests/`):** CRC-32C known-answer vectors and `AT_HWCAP` parity (`test_crc32c`), log-linear histogram bounds (`test_hist`), 10M-event cross-core SPSC ordering (`test_shm_ring`), `STRICT` vs `--crash-tolerant --repair` (`test_recover`), and `simfs` page/directory boundary crash simulation (`test_crashsim`).
- **Integration & regression (`pytest`):** Clean `SIGTERM` shutdown, epoch handoff, oracle collision safety, retention, budget-protection crash safety, `F6` harness checks, and headless `tmux`/`asciinema` demo tests.
- **Sanitizers:** ASan/UBSan and TSan/UBSan (`make sanitizers`) on both `x86_64` and `arm64` CI (using `sudo sysctl vm.mmap_rnd_bits=28` for TSan on ARM64).
- **Fuzzing (`fuzz/fuzz_recover.c`):** 60 s `clang` libFuzzer + ASan/UBSan smoke test on `x86_64` CI verifying 5 invariants including an independent bitwise CRC-32C reference oracle. A short smoke run increases confidence but does **not** prove exhaustive correctness.

---

## Reproduction

```bash
# Re-generate plots from results/eval_summary.csv
pip install -r analysis/requirements.txt
python3 analysis/plot_graphs.py

# Re-generate fuzz corpus seeds and docs/format.md from compiled binaries (uses /dev/shm)
python3 scripts/gen_fuzz_corpus.py --build-dir build --out-dir fuzz/corpus
python3 scripts/gen_format_doc.py --build-dir build --out docs/format.md

# Run the libFuzzer harness on x86_64 with clang
clang -std=c11 -O1 -g -fsanitize=fuzzer,address,undefined -Iinclude \
  fuzz/fuzz_recover.c src/recover_core.c src/wal_io.c src/crc32c.c -o build/fuzz_recover
./build/fuzz_recover fuzz/corpus -max_total_time=60
```

---

## Known Limitations & Trade-Offs

- **No physical power-cut testing:** `F6` uses Linux `dm-flakey` at the block layer and does not exercise a microSD controller's volatile cache or hardware write reordering.
- **FTL & TBW uncertainty:** `/sys/block/mmcblk0/stat` measures host block-layer sectors, not physical NAND writes. Consumer microSD cards rarely publish TBW ratings; `40 TB` is strictly an illustrative assumption.
- **Single-producer SPSC:** Multi-sensor systems require either multiplexing into one producer or extending the architecture to multiple rings.
- **Clock assumptions:** Raspberry Pi 5 lacks a battery-backed RTC by default, so `CLOCK_REALTIME` fields are informational only.
- **No standards certification:** This project does not claim compliance with DO-178, ISO 26262, or any EDR standard.

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — Data flow, SHM layout, memory ordering, epoch handoff, rotation, and recovery lifecycle.
- [docs/design-decisions.md](docs/design-decisions.md) — Engineering trade-offs and rejected alternatives.
- [docs/format.md](docs/format.md) — Script-generated WAL binary format walkthrough with real hexdumps.
- [docs/interview.md](docs/interview.md) — 12 concise engineering Q&A grounded in actual measurements.
- [results/eval_summary.csv](results/eval_summary.csv) — Machine-readable summary of E1, E1b, E2, E3, F6, and E4.

---

## License

MIT License — see [LICENSE](LICENSE). Copyright (c) 2026 Harsh Sharma.
