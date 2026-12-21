#!/usr/bin/env python3
"""Generate all 4 Phase 5 Matplotlib figures from immutable raw JSONL + saved F6 CI log.

Labels explicitly distinguish:
  - durable_commit vs write_return_only (none) vs flush_return_only (naive weak ref)
  - 2 s short burst ramp vs indefinite steady-state
  - Pi 5 microSD ext4 vs Pi 5 RAM-only vs GitHub Actions CI dm-flakey ext4
  - Omitted/timed-out fsync-batch1 under approved 5.00 GB budget protection
"""
import argparse
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

COLORS = {
    "none": "#6c757d",
    "fdatasync-100ms": "#1f77b4",
    "fdatasync-10ms": "#17becf",
    "fsync-batch64": "#2ca02c",
    "fsync-batch1": "#ff7f0e",
    "odirect-10ms": "#9467bd",
    "naive": "#d62728",
    "batch100": "#1f77b4",
    "odirect": "#9467bd",
}


def load_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_f6_log(log_path):
    p = Path(log_path)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        idx = line.find('{"case": "F6"')
        if idx >= 0:
            out.append(json.loads(line[idx:]))
    return out


def plot_e1(e1, out_dir):
    modes = []
    for r in e1:
        if "writer" in r and r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    x = np.arange(len(modes))
    tp_med, tp_lo, tp_hi = [], [], []
    lat_med, lat_lo, lat_hi = [], [], []
    for m in modes:
        sub = [r for r in e1 if r["mode_id"] == m and "writer" in r]
        tps = [r["writer"]["committed_evps"] for r in sub]
        tp_med.append(statistics.median(tps))
        tp_lo.append(statistics.median(tps) - min(tps))
        tp_hi.append(max(tps) - statistics.median(tps))
        if m == "naive":
            key = "fflush_p99_ns"
        elif m == "none":
            key = "write_ret_p99_ns"
        else:
            key = "commit_p99_ns"
        lats = [r["writer"][key] / 1e6 for r in sub]
        lat_med.append(statistics.median(lats))
        lat_lo.append(statistics.median(lats) - min(lats))
        lat_hi.append(max(lats) - statistics.median(lats))

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.5, 5.5))
    bar_colors = [COLORS.get(m, "#333333") for m in modes]
    labels = []
    for m in modes:
        if m == "naive":
            labels.append("naive\n(fflush return,\nweak ref)")
        elif m == "none":
            labels.append("none\n(write-return,\nnot durable)")
        else:
            labels.append(m)

    ax1.bar(x, tp_med, yerr=[tp_lo, tp_hi], color=bar_colors, capsize=4, edgecolor="black", linewidth=0.6)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, rotation=20, ha="right", fontsize=8.5)
    ax1.set_ylabel("Committed Throughput (events/s)")
    ax1.set_title("E1: Committed Throughput (Pi 5 microSD ext4)")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    ax2.bar(x, lat_med, yerr=[lat_lo, lat_hi], color=bar_colors, capsize=4, edgecolor="black", linewidth=0.6)
    ax2.set_yscale("log")
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=20, ha="right", fontsize=8.5)
    ax2.set_ylabel("Per-Run p99 Latency (ms, log scale)")
    ax2.set_title("E1: p99 Latency (sync commit vs write/fflush return)")
    ax2.grid(axis="y", which="both", linestyle="--", alpha=0.4)

    fig.suptitle(
        "E1 — Durability vs. Throughput & Latency (median & [min, max], 3 reps)\n"
        "fsync-batch1 omitted: r0 timed out at 60 s (~1.2 MB logical / ~306.5 MB blk, ~255x est.); r1/r2 skipped (budget protection)",
        fontsize=10.5,
    )
    fig.tight_layout()
    fig.savefig(out_dir / "e1_throughput_latency.png", dpi=150)
    plt.close(fig)


def plot_e1b(e1b, out_dir):
    modes = []
    for r in e1b:
        if r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    fig, ax = plt.subplots(figsize=(10.5, 5.4))
    for m in modes:
        sub = sorted([r for r in e1b if r["mode_id"] == m], key=lambda r: r["rate_req_evps"])
        xs = [r["rate_req_evps"] / 1000.0 for r in sub]
        ys = [r["writer"]["committed_evps"] / 1000.0 for r in sub]
        lbl = f"{m} (write-return only)" if m == "none" else m
        ax.plot(xs, ys, marker="o", linewidth=2, color=COLORS.get(m, "#333333"), label=lbl)
    ax.plot([0, 200], [0, 200], "k--", alpha=0.4, label="ideal (requested = committed)")
    ax.set_xlabel("Requested Producer Rate (k events/s)")
    ax.set_ylabel("Achieved Committed Throughput (k events/s)")
    ax.set_title("E1b — 2 s Short Burst Rate Ramp (Pi 5 microSD ext4; not indefinite steady-state)")
    ax.text(
        0.02, 0.96,
        "fsync-batch1 (5k/10k/20k) intentionally omitted\nunder approved 5.00 GB budget protection",
        transform=ax.transAxes, va="top", fontsize=8.5,
        bbox=dict(boxstyle="round,pad=0.3", facecolor="#fff3cd", edgecolor="#856404", alpha=0.9),
    )
    ax.legend(fontsize=8.5, loc="lower right")
    ax.grid(True, linestyle="--", alpha=0.4)
    fig.tight_layout()
    fig.savefig(out_dir / "e1b_rate_ramp.png", dpi=150)
    plt.close(fig)


def plot_e2(e2, out_dir):
    d = e2[0]["result"]
    names = ["crc32c_sw\n(slice-by-8 LUT)", "crc32c_hw\n(ARMv8 __crc32cd)"]
    mbps = [d["sw_mbps"], d["hw_mbps"]]
    ns_rec = [d["sw_ns_per_rec"], d["hw_ns_per_rec"]]
    colors = ["#4e79a7", "#59a14f"]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.2, 4.6))
    b1 = ax1.bar(names, mbps, color=colors, edgecolor="black", linewidth=0.6, width=0.55)
    ax1.set_ylabel("Throughput (MB/s)")
    ax1.set_title(f"Throughput (speedup: {d['speedup']:.3f}x)")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    for bar, v in zip(b1, mbps):
        ax1.text(bar.get_x() + bar.get_width() / 2, v, f"{v:,.1f} MB/s", ha="center", va="bottom", fontsize=9)

    b2 = ax2.bar(names, ns_rec, color=colors, edgecolor="black", linewidth=0.6, width=0.55)
    ax2.set_ylabel("Time per 64 B Record (ns)")
    ax2.set_title("Latency per Record (lower is better)")
    ax2.grid(axis="y", linestyle="--", alpha=0.4)
    for bar, v in zip(b2, ns_rec):
        ax2.text(bar.get_x() + bar.get_width() / 2, v, f"{v:.2f} ns", ha="center", va="bottom", fontsize=9)

    fig.suptitle(f"E2 — CRC-32C SW vs. HW on Pi 5 (RAM only, 10M × 64 B, CPU 0, parity={d['parity_ok']})", fontsize=11.0)
    fig.tight_layout()
    fig.savefig(out_dir / "e2_crc32c_speedup.png", dpi=150)
    plt.close(fig)


def plot_e3_e4(f6_trials, e4, out_dir):
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.2, 5.2))

    f6_modes = ["none", "naive", "batch100", "odirect"]
    lost_sums = [sum(t["lost_pre_drop"] for t in f6_trials if t["mode"] == m) for m in f6_modes]
    f6_labels = ["none\n(CI ctrl)", "naive\n(CI weak ref)", "batch100\n(CI sync)", "odirect\n(CI sync)"]
    bars = ax1.bar(f6_labels, lost_sums, color=[COLORS.get(m, "#333") for m in f6_modes], edgecolor="black", linewidth=0.6)
    ax1.set_ylabel("Total Pre-Drop Acknowledged Records Lost (10 trials)")
    ax1.set_title("E3 / F6 — Pre-Drop Loss (CI dm-flakey ext4, 76b5001)")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    for bar, v in zip(bars, lost_sums):
        ax1.text(bar.get_x() + bar.get_width() / 2, v, f"{v:,}", ha="center", va="bottom", fontsize=9)

    if e4:
        samples = e4[0]["samples"]
        ts = [s["t_s"] / 60.0 for s in samples]
        temps = [s["temp_c"] for s in samples]
        blks = [s["block_bytes_so_far"] / 1e6 for s in samples]
        ax2.plot(ts, temps, color="#d62728", linewidth=1.8, label="SoC temp (°C)")
        ax2.set_xlabel("Elapsed Time (minutes)")
        ax2.set_ylabel("SoC Temperature (°C)", color="#d62728")
        ax2.tick_params(axis="y", labelcolor="#d62728")
        ax2.grid(True, linestyle="--", alpha=0.4)
        ax2b = ax2.twinx()
        ax2b.plot(ts, blks, color="#1f77b4", linewidth=1.8, linestyle="--", label="mmcblk0 written (MB)")
        ax2b.set_ylabel("Measured Block Bytes Written (MB)", color="#1f77b4")
        ax2b.tick_params(axis="y", labelcolor="#1f77b4")
        ax2.set_title("E4 — 10-min Soak + stress-ng (cores 2-3, Pi 5 microSD)")
    else:
        ax2.text(0.5, 0.5, "No E4 data", ha="center", va="center")

    fig.suptitle(
        "E3 / F6 (GitHub Actions dm-flakey, not Pi microSD) & E4 (Pi 5 10-min Soak: 6M committed, 0 drops, 16-seg retention)",
        fontsize=10.8,
    )
    fig.tight_layout()
    fig.savefig(out_dir / "e3_e4_resilience_soak.png", dpi=150)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--f6-log", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, default=Path("analysis/figures"))
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    e1 = load_jsonl(args.raw_dir / "e1.jsonl")
    e1b = load_jsonl(args.raw_dir / "e1b.jsonl")
    e2 = load_jsonl(args.raw_dir / "e2.jsonl")
    e4 = load_jsonl(args.raw_dir / "e4.jsonl")
    f6 = parse_f6_log(args.f6_log)

    if e1:
        plot_e1(e1, args.out_dir)
    if e1b:
        plot_e1b(e1b, args.out_dir)
    if e2:
        plot_e2(e2, args.out_dir)
    plot_e3_e4(f6, e4, args.out_dir)
    print(f"Generated plots in {args.out_dir}")


if __name__ == "__main__":
    main()
