#!/usr/bin/env python3
"""Generate all 4 benchmark Matplotlib figures.

Default mode (works from a completely clean checkout with no private raw logs):
    python3 analysis/plot_graphs.py

Advanced mode (regenerate from immutable raw JSONL + saved F6 CI log):
    python3 analysis/plot_graphs.py --raw-dir results/phase5_raw --f6-log /path/to/f6_trials.log

Visual integrity:
  - Hatched bars mark lower bounds when overflow prevents an exact median.
  - Mixed runs with a known median omit the unknown upper range.
  - Clearly distinguishes durable_commit vs write_return_only (none) vs flush_return_only (naive).
"""
import argparse
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from analyze_results import (HIST_RANGE_LIMIT_MS, censored_median, export_plot_data,
                             has_plot_data, is_v1_dataset)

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


def plot_e1(e1_entries, out_dir, limit_ms=HIST_RANGE_LIMIT_MS, *, v1=False):
    modes = []
    for r in e1_entries:
        if r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    x = np.arange(len(modes))
    tp_med, tp_lo, tp_hi = [], [], []
    lat_heights, lat_lo, lat_hi, lat_censored, lat_max_notes = [], [], [], [], []
    for m in modes:
        sub = [r for r in e1_entries if r["mode_id"] == m]
        tps = [r["committed_evps"] for r in sub]
        tp_med.append(statistics.median(tps))
        tp_lo.append(statistics.median(tps) - min(tps))
        tp_hi.append(max(tps) - statistics.median(tps))

        n_ovf = sum(1 for r in sub if r.get("p99_overflow"))
        if n_ovf == len(sub):
            lat_heights.append(limit_ms)
            lat_lo.append(0.0)
            lat_hi.append(0.0)
            lat_censored.append(True)
            max_vals = [r["max_ms"] for r in sub if r.get("max_ms") is not None]
            label = "≥4,295 ms" if v1 else f"≥{np.floor(limit_ms * 1000) / 1000:,.3f} ms"
            lat_max_notes.append(f"{label}\n(max {max(max_vals):,.0f})" if max_vals else label)
        elif n_ovf:
            measured = [r["p99_ms"] for r in sub if not r.get("p99_overflow")]
            median = censored_median(measured, n_ovf)
            # With an even split the lower bound can be below the ceiling.
            lower = statistics.median(measured + [limit_ms] * n_ovf)
            lat_heights.append(lower if median is None else median)
            lat_lo.append(0.0)
            lat_hi.append(0.0)
            lat_censored.append(median is None)
            note = f"{n_ovf}/{len(sub)} overflow"
            if median is None:
                note = f"≥{np.floor(lower * 1000) / 1000:,.3f} ms\n{note}"
            lat_max_notes.append(note)
        else:
            lats = [r["p99_ms"] for r in sub]
            lat_med = statistics.median(lats)
            lat_heights.append(lat_med)
            lat_lo.append(lat_med - min(lats))
            lat_hi.append(max(lats) - lat_med)
            lat_censored.append(False)
            lat_max_notes.append("")

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.8, 5.8))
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
    ax1.set_title("E1: Committed Throughput (Pi 5 microSD ext4)" if v1 else "E1: Committed throughput")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)

    for i, (h, c, note) in enumerate(zip(lat_heights, lat_censored, lat_max_notes)):
        if c:
            ax2.bar(
                x[i], h, color=bar_colors[i], edgecolor="black", linewidth=0.8,
                hatch="///", alpha=0.82,
            )
            ax2.annotate(
                note,
                xy=(x[i], h),
                xytext=(x[i], h * 1.45),
                ha="center", va="bottom", fontsize=7.5, fontweight="bold",
                arrowprops=dict(arrowstyle="->", color="black", lw=1.0),
            )
        elif note:
            # The median is known but the upper end of the range is not.
            ax2.bar(x[i], h, color=bar_colors[i], edgecolor="black", linewidth=0.6)
            ax2.text(x[i], h * 1.12, note, ha="center", va="bottom", fontsize=7.5)
        else:
            ax2.bar(
                x[i], h, yerr=[[lat_lo[i]], [lat_hi[i]]], color=bar_colors[i],
                capsize=4, edgecolor="black", linewidth=0.6,
            )

    ax2.axhline(limit_ms, color="#b22222", linestyle="--", linewidth=1.1, label=f"Histogram cap ({limit_ms:,.1f} ms = 2³² ns)")
    ax2.set_yscale("log")
    ax2.set_ylim(0.4, limit_ms * 4.5)
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=20, ha="right", fontsize=8.5)
    ax2.set_ylabel("Per-Run p99 Latency (ms, log scale)")
    ax2.set_title("E1: p99 Latency (hatched = overflow-censored ≥2³² ns)"
                  if v1 else "E1: Median p99 latency (hatched bars show lower bounds)")
    ax2.legend(fontsize=8.0, loc="upper left")
    ax2.grid(axis="y", which="both", linestyle="--", alpha=0.4)

    fig.suptitle(
        "E1 — Durability vs. Throughput & Latency (median & [min, max], 3 reps)\n"
        "fsync-batch1 omitted: r0 timed out at 60 s (~1.2 MB logical / ~306.5 MB blk, ~255x est.); r1/r2 skipped (budget protection)"
        if v1 else "E1 — Throughput and latency (median and range)",
        fontsize=10.3,
    )
    fig.tight_layout()
    fig.savefig(out_dir / "e1_throughput_latency.png", dpi=150)
    plt.close(fig)


def plot_e1b(e1b_entries, out_dir, *, v1=False):
    modes = []
    for r in e1b_entries:
        if r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    fig, ax = plt.subplots(figsize=(10.5, 5.4))
    for m in modes:
        sub = sorted([r for r in e1b_entries if r["mode_id"] == m], key=lambda r: r["rate_req_evps"])
        xs = [r["rate_req_evps"] / 1000.0 for r in sub]
        ys = [r["committed_evps"] / 1000.0 for r in sub]
        lbl = f"{m} (write-return only)" if m == "none" else m
        ax.plot(xs, ys, marker="o", linewidth=2, color=COLORS.get(m, "#333333"), label=lbl)
    ax.plot([0, 200], [0, 200], "k--", alpha=0.4, label="ideal (requested = committed)")
    ax.set_xlabel("Requested Producer Rate (k events/s)")
    ax.set_ylabel("Achieved Committed Throughput (k events/s)")
    ax.set_title("E1b — 2 s Short Burst Rate Ramp (Pi 5 microSD ext4; not indefinite steady-state)"
                 if v1 else "E1b — Requested and committed rates")
    if v1:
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


def plot_e2(d, out_dir, *, v1=False):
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

    fig.suptitle(f"E2 — CRC-32C SW vs. HW on Pi 5 (RAM only, 10M × 64 B, CPU 0, parity={d['parity_ok']})"
                 if v1 else f"E2 — CRC-32C software vs. hardware (parity={d['parity_ok']})",
                 fontsize=11.0)
    fig.tight_layout()
    fig.savefig(out_dir / "e2_crc32c_speedup.png", dpi=150)
    plt.close(fig)


def plot_e3_e4(f6_summary, e4_samples, out_dir, *, v1=False):
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.2, 5.2))

    f6_modes = ["none", "naive", "batch100", "odirect"]
    by_mode = {row["mode"]: row["lost_pre_drop_sum"] for row in f6_summary}
    f6_modes = [m for m in f6_modes if m in by_mode]
    lost_sums = [by_mode[m] for m in f6_modes]
    f6_labels = ["none\n(CI ctrl)", "naive\n(CI weak ref)", "batch100\n(CI sync)", "odirect\n(CI sync)"]
    if not v1:
        counts = {row["mode"]: row["trials"] for row in f6_summary}
        f6_labels = [f"{m}\n(n={counts[m]})" for m in f6_modes]
    if not f6_modes:
        ax1.text(0.5, 0.5, "No F6 data", transform=ax1.transAxes, ha="center")
        ax1.set_axis_off()
    bars = ax1.bar(f6_labels, lost_sums, color=[COLORS.get(m, "#333") for m in f6_modes], edgecolor="black", linewidth=0.6)
    ax1.set_ylabel("Total Pre-Drop Acknowledged Records Lost (10 trials)"
                   if v1 else "Pre-drop acknowledged records lost (total)")
    ax1.set_title("E3 / F6 — Pre-Drop Loss (CI dm-flakey ext4, 76b5001)"
                  if v1 else "F6 — Pre-drop loss")
    ax1.grid(axis="y", linestyle="--", alpha=0.4)
    for bar, v in zip(bars, lost_sums):
        ax1.text(bar.get_x() + bar.get_width() / 2, v, f"{v:,}", ha="center", va="bottom", fontsize=9)

    if e4_samples:
        ts = [s["t_s"] / 60.0 for s in e4_samples]
        temps = [s["temp_c"] for s in e4_samples]
        blks = [s["block_bytes_so_far"] / 1e6 for s in e4_samples]
        ax2.plot(ts, temps, color="#d62728", linewidth=1.8, label="SoC temp (°C)")
        ax2.set_xlabel("Elapsed Time (minutes)")
        ax2.set_ylabel("SoC Temperature (°C)", color="#d62728")
        ax2.tick_params(axis="y", labelcolor="#d62728")
        ax2.grid(True, linestyle="--", alpha=0.4)
        ax2b = ax2.twinx()
        ax2b.plot(ts, blks, color="#1f77b4", linewidth=1.8, linestyle="--", label="mmcblk0 written (MB)" if v1 else "Block writes (MB)")
        ax2b.set_ylabel("Measured Block Bytes Written (MB)", color="#1f77b4")
        ax2b.tick_params(axis="y", labelcolor="#1f77b4")
        ax2.set_title("E4 — 10-min Soak + stress-ng (cores 2-3, Pi 5 microSD)"
                      if v1 else "E4 — Temperature and block writes")
    else:
        ax2.text(0.5, 0.5, "No E4 data", ha="center", va="center")

    fig.suptitle(
        "E3 / F6 (GitHub Actions dm-flakey, not Pi microSD) & E4 (Pi 5 10-min Soak: 6M committed, 0 drops, 16-seg retention)"
        if v1 else "Storage fault and soak measurements",
        fontsize=10.8,
    )
    fig.tight_layout()
    fig.savefig(out_dir / "e3_e4_resilience_soak.png", dpi=150)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plot-data", type=Path, default=Path("results/plot_data.json"),
        help="sanitized public plot dataset (default: results/plot_data.json)",
    )
    parser.add_argument("--raw-dir", type=Path, help="optional private raw JSONL dir (overrides --plot-data)")
    parser.add_argument("--f6-log", type=Path, help="optional saved f6_trials.log (used with --raw-dir)")
    parser.add_argument("--out-dir", type=Path, default=Path("analysis/figures"))
    args = parser.parse_args()

    if args.f6_log and not args.raw_dir:
        parser.error("--f6-log requires --raw-dir")
    if args.raw_dir:
        if not args.raw_dir.is_dir():
            parser.error(f"Raw input directory not found: {args.raw_dir}")
        try:
            pdata = export_plot_data(args.raw_dir, args.f6_log)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"Invalid benchmark input: {exc}")
    else:
        if not args.plot_data.is_file():
            raise SystemExit(
                f"Plot dataset not found: {args.plot_data}. "
                "Provide --plot-data or --raw-dir/--f6-log."
            )
        pdata = json.loads(args.plot_data.read_text(encoding="utf-8"))

    if not has_plot_data(pdata):
        parser.error("No plottable measurements found")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    v1 = is_v1_dataset(pdata)
    limit_ms = pdata.get("hist_range_limit_ms", HIST_RANGE_LIMIT_MS)
    if pdata.get("e1"):
        plot_e1(pdata["e1"], args.out_dir, limit_ms=limit_ms, v1=v1)
    if pdata.get("e1b"):
        plot_e1b(pdata["e1b"], args.out_dir, v1=v1)
    if pdata.get("e2"):
        plot_e2(pdata["e2"], args.out_dir, v1=v1)
    if pdata.get("f6") or pdata.get("e4_samples"):
        plot_e3_e4(pdata.get("f6", []), pdata.get("e4_samples", []), args.out_dir, v1=v1)
    print(f"Generated plots in {args.out_dir}")


if __name__ == "__main__":
    main()
