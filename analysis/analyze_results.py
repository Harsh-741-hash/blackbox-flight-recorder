#!/usr/bin/env python3
"""Aggregate Phase 5 raw JSONL records (+ Phase 4 F6 CI log) into results/eval_summary.csv.

Evidence & statistics policy:
  - Raw JSONL files are never modified.
  - Reports per-run MEDIAN and [min, max] range across repetitions (never averages percentiles).
  - Separates measured logical bytes, reconstructed/estimated logical bytes, and measured block-layer bytes.
  - Explicitly labels latency_kind: durable_commit vs write_return_only vs flush_return_only.
  - Explicitly labels experiment status: completed, timeout_60s_saturated, skipped_budget_protection, reused_ci_phase4.
  - Clearly distinguishes Pi microSD ext4, Pi RAM/tmpfs, and CI dm-flakey evidence.
"""
import argparse
import csv
import json
from pathlib import Path
import statistics

RECORD_BYTES = 64
TBW_ASSUMED_BYTES = 40_000_000_000_000  # illustrative 40 TB assumed consumer microSD


def load_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_f6_ci_log(log_path):
    p = Path(log_path)
    if not p.is_file():
        return []
    trials = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        idx = line.find('{"case": "F6"')
        if idx >= 0:
            trials.append(json.loads(line[idx:]))
    return trials


def reconstruct_e3_logical(case, trials):
    """Best-effort lower-bound logical bytes from preserved E3 trial JSON."""
    if case in ("F2", "F3", "F3b"):
        return 0
    if case == "F1":
        rec_b = sum(t.get("valid", 0) * RECORD_BYTES for t in trials)
        pad_b = sum(t.get("pad", 0) * RECORD_BYTES for t in trials)
        hdr_b = sum(2 * RECORD_BYTES for t in trials if t.get("mode") != "naive")
        return rec_b + pad_b + hdr_b
    if case == "F4":
        return len(trials) * 20 * 1_048_576
    if case == "F5":
        return sum(t.get("valid", 0) * RECORD_BYTES + RECORD_BYTES for t in trials)
    return 0


def med(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def fmt(v, digits=2):
    if v is None:
        return ""
    if isinstance(v, int):
        return str(v)
    return f"{v:.{digits}f}"


def latency_kind_for(mode_id):
    if mode_id == "naive":
        return "flush_return_only"
    if mode_id == "none":
        return "write_return_only"
    return "durable_commit"


def build_rows(raw_dir, f6_log=None):
    rows = []
    state_path = Path(raw_dir) / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {"completed_runs": {}}

    # ---- E1 ----
    e1 = load_jsonl(Path(raw_dir) / "e1.jsonl")
    modes = []
    for r in e1:
        if r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    for m in modes:
        sub = [r for r in e1 if r["mode_id"] == m]
        full_sub = [r for r in sub if "writer" in r]
        if not full_sub:
            est_log = sum(r.get("logical_bytes", 0) for r in sub)
            blk_b = sum(r.get("block_bytes", 0) for r in sub)
            wamp = [r["write_amp"] for r in sub if r.get("write_amp") is not None]
            rows.append({
                "experiment": "E1",
                "mode": m,
                "status": sub[0].get("status", "incomplete"),
                "latency_kind": "n/a",
                "evidence_type": "pi_microsd_ext4",
                "trials": len(sub),
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": est_log,
                "block_bytes_measured": blk_b,
                "write_amp_med": fmt(med(wamp), 1),
                "notes": (
                    "INCOMPLETE 60s timeout; logical_bytes (~1.2 MB) from du -sh; "
                    "~255.4x write amp is an estimate from this incomplete trial, not steady-state; "
                    "r1/r2 skipped under approved 5.00 GB budget protection"
                ),
            })
            continue
        sub = full_sub
        w_evps = [r["writer"]["committed_evps"] for r in sub]
        p_off = [r["producer"]["offered"] / max(r["producer"]["elapsed_s"], 1e-9) for r in sub]
        p_enq = [r["producer"]["enqueued"] / max(r["producer"]["elapsed_s"], 1e-9) for r in sub]
        drops = [r["producer"]["dropped"] for r in sub]
        log_b = [r["logical_bytes"] for r in sub]
        blk_b = [r["block_bytes"] for r in sub]
        wamp = [r["write_amp"] for r in sub if r["write_amp"] is not None]
        if m == "naive":
            c50, c99, c999 = [], [], []
            wr50, wr99, wr999 = [], [], []
            fl50 = [r["writer"]["fflush_p50_ns"] / 1e6 for r in sub]
            fl99 = [r["writer"]["fflush_p99_ns"] / 1e6 for r in sub]
            fl999 = [r["writer"]["fflush_p999_ns"] / 1e6 for r in sub]
            ovf = [r["writer"]["fflush_overflow"] for r in sub]
            seal = []
            pad_pct = 0.0
            note = "per-run median (3 reps); naive reports fflush()-return latency only (weak ref, not durable)"
        elif m == "none":
            c50, c99, c999 = [], [], []
            wr50 = [r["writer"]["write_ret_p50_ns"] / 1e6 for r in sub]
            wr99 = [r["writer"]["write_ret_p99_ns"] / 1e6 for r in sub]
            wr999 = [r["writer"]["commit_p999_ns"] / 1e6 for r in sub]
            fl50, fl99, fl999 = [], [], []
            ovf = [r["writer"]["commit_overflow"] for r in sub]
            seal = [r["writer"]["seal_max_ns"] / 1e6 for r in sub]
            tot_recs = sum(r["writer"]["committed"] + r["writer"]["pad_records"] for r in sub)
            tot_pad = sum(r["writer"]["pad_records"] for r in sub)
            pad_pct = (100.0 * tot_pad / tot_recs) if tot_recs > 0 else 0.0
            note = "per-run median (3 reps); write-return only (not durable on power loss); durable commit fields left empty"
        else:
            c50 = [r["writer"]["commit_p50_ns"] / 1e6 for r in sub]
            c99 = [r["writer"]["commit_p99_ns"] / 1e6 for r in sub]
            c999 = [r["writer"]["commit_p999_ns"] / 1e6 for r in sub]
            wr50 = [r["writer"]["write_ret_p50_ns"] / 1e6 for r in sub]
            wr99 = [r["writer"]["write_ret_p99_ns"] / 1e6 for r in sub]
            wr999 = []
            fl50, fl99, fl999 = [], [], []
            ovf = [r["writer"]["commit_overflow"] for r in sub]
            seal = [r["writer"]["seal_max_ns"] / 1e6 for r in sub]
            tot_recs = sum(r["writer"]["committed"] + r["writer"]["pad_records"] for r in sub)
            tot_pad = sum(r["writer"]["pad_records"] for r in sub)
            pad_pct = (100.0 * tot_pad / tot_recs) if tot_recs > 0 else 0.0
            note = "per-run median (3 reps); seal spike reported separately"
        rows.append({
            "experiment": "E1",
            "mode": m,
            "status": "completed",
            "latency_kind": latency_kind_for(m),
            "evidence_type": "pi_microsd_ext4",
            "trials": len(sub),
            "offered_evps_med": fmt(med(p_off), 1),
            "enqueued_evps_med": fmt(med(p_enq), 1),
            "committed_evps_med": fmt(med(w_evps), 1),
            "committed_evps_min": fmt(min(w_evps), 1),
            "committed_evps_max": fmt(max(w_evps), 1),
            "drops_total": sum(drops),
            "commit_p50_ms_med": fmt(med(c50), 3),
            "commit_p99_ms_med": fmt(med(c99), 3),
            "commit_p999_ms_med": fmt(med(c999), 3),
            "write_ret_p50_ms_med": fmt(med(wr50), 3),
            "write_ret_p99_ms_med": fmt(med(wr99), 3),
            "write_ret_p999_ms_med": fmt(med(wr999), 3),
            "fflush_p50_ms_med": fmt(med(fl50), 3),
            "fflush_p99_ms_med": fmt(med(fl99), 3),
            "fflush_p999_ms_med": fmt(med(fl999), 3),
            "seal_max_ms_med": fmt(med(seal), 3),
            "overflow_total": sum(ovf),
            "logical_bytes_measured": sum(log_b),
            "logical_bytes_estimated": 0,
            "block_bytes_measured": sum(blk_b),
            "write_amp_med": fmt(med(wamp), 3),
            "pad_pct": fmt(pad_pct, 2),
            "notes": note,
        })

    # ---- E1b ----
    for r in load_jsonl(Path(raw_dir) / "e1b.jsonl"):
        rows.append({
            "experiment": "E1b",
            "mode": f"{r['mode_id']}@{r['rate_req_evps']}",
            "status": "completed",
            "latency_kind": latency_kind_for(r["mode_id"]),
            "evidence_type": "pi_microsd_ext4",
            "trials": 1,
            "offered_evps_med": fmt(r["rate_req_evps"], 1),
            "enqueued_evps_med": fmt(r["producer"]["enqueued"] / max(r["producer"]["elapsed_s"], 1e-9), 1),
            "committed_evps_med": fmt(r["writer"]["committed_evps"], 1),
            "drops_total": r["producer"]["dropped"],
            "logical_bytes_measured": r["logical_bytes"],
            "logical_bytes_estimated": 0,
            "block_bytes_measured": r["block_bytes"],
            "write_amp_med": fmt(r["write_amp"], 3),
            "notes": f"2s short burst ramp (not indefinite steady-state); writer_elapsed_s={r['writer']['elapsed_s']}",
        })
    # Record intentionally skipped E1b fsync-batch1 steps honestly
    for rate in (5000, 10000, 20000):
        rid = f"E1b-fsync-batch1-{rate}"
        if state.get("completed_runs", {}).get(rid, {}).get("status") == "skipped_budget_protection":
            rows.append({
                "experiment": "E1b",
                "mode": f"fsync-batch1@{rate}",
                "status": "skipped_budget_protection",
                "latency_kind": "n/a",
                "evidence_type": "pi_microsd_ext4",
                "trials": 0,
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": 0,
                "block_bytes_measured": 0,
                "notes": "intentionally skipped (approved budget protection after E1 fsync-batch1 timeout)",
            })

    # ---- E2 ----
    for r in load_jsonl(Path(raw_dir) / "e2.jsonl"):
        d = r["result"]
        rows.append({
            "experiment": "E2",
            "mode": "crc32c_sw",
            "status": "completed",
            "latency_kind": "cpu_compute",
            "evidence_type": "pi_ram_only",
            "trials": 1,
            "logical_bytes_measured": 0,
            "logical_bytes_estimated": 0,
            "block_bytes_measured": 0,
            "notes": f"mbps={d['sw_mbps']} ns_per_rec={d['sw_ns_per_rec']} checksum={d['sw_checksum']} parity={d['parity_ok']} cpu={d['cpu_actual']}",
        })
        if d.get("hw_available"):
            rows.append({
                "experiment": "E2",
                "mode": "crc32c_hw",
                "status": "completed",
                "latency_kind": "cpu_compute",
                "evidence_type": "pi_ram_only",
                "trials": 1,
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": 0,
                "block_bytes_measured": 0,
                "notes": f"mbps={d['hw_mbps']} ns_per_rec={d['hw_ns_per_rec']} speedup={d['speedup']}x checksum={d['hw_checksum']} parity={d['parity_ok']} cpu={d['cpu_actual']}",
            })

    # ---- E3 (F1-F5 from Pi, with reconstructed logical bytes) ----
    for r in load_jsonl(Path(raw_dir) / "e3.jsonl"):
        case = r["case"]
        is_card = r["storage"] == "card_ext4"
        recon = reconstruct_e3_logical(case, r.get("trials", [])) if is_card else 0
        old_est = r.get("logical_bytes_est", 0)
        rows.append({
            "experiment": "E3",
            "mode": case,
            "status": "completed",
            "latency_kind": "n/a",
            "evidence_type": "pi_microsd_ext4" if is_card else "pi_tmpfs",
            "trials": r["executed_trials"],
            "logical_bytes_measured": 0,
            "logical_bytes_estimated": recon,
            "block_bytes_measured": r.get("block_bytes", 0),
            "notes": (
                f"rc={r['rc']} elapsed_s={r['wall_elapsed_s']}; "
                f"reconstructed_logical_lower_bound={recon} B (old_proj={old_est} B)"
                if is_card else f"rc={r['rc']} elapsed_s={r['wall_elapsed_s']}; tmpfs fixture"
            ),
        })

    # ---- F6 (reused from accepted Phase 4 CI logs) ----
    if f6_log:
        f6 = parse_f6_ci_log(f6_log)
        for m in ("none", "batch100", "odirect", "naive"):
            sub = [t for t in f6 if t["mode"] == m]
            if not sub:
                continue
            lost_pre = sum(t["lost_pre_drop"] for t in sub)
            bad = sum(t["bad_records"] for t in sub)
            dups = sum(t["duplicates"] for t in sub)
            rows.append({
                "experiment": "F6",
                "mode": m,
                "status": "reused_ci_phase4",
                "latency_kind": "n/a",
                "evidence_type": "ci_dm_flakey_ext4",
                "trials": len(sub),
                "drops_total": lost_pre,
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": 0,
                "block_bytes_measured": 0,
                "notes": f"Phase 4 commit 76b5001 CI run 50705863922; lost_pre_drop_sum={lost_pre} dups={dups} bad={bad} oracle_range=[{min(t['oracle'] for t in sub)}..{max(t['oracle'] for t in sub)}]",
            })

    # ---- E4 ----
    for r in load_jsonl(Path(raw_dir) / "e4.jsonl"):
        w = r["writer"]
        p = r["producer"]
        rec = r.get("recover") or {}
        blk = r["block_bytes"]
        rows.append({
            "experiment": "E4",
            "mode": "soak-600s-stress",
            "status": "completed",
            "latency_kind": "durable_commit",
            "evidence_type": "pi_microsd_ext4",
            "trials": 1,
            "offered_evps_med": fmt(p["offered"] / max(p["elapsed_s"], 1e-9), 1),
            "enqueued_evps_med": fmt(p["enqueued"] / max(p["elapsed_s"], 1e-9), 1),
            "committed_evps_med": fmt(w["committed_evps"], 1),
            "drops_total": p["dropped"],
            "commit_p50_ms_med": fmt(w["commit_p50_ns"] / 1e6, 3),
            "commit_p99_ms_med": fmt(w["commit_p99_ns"] / 1e6, 3),
            "commit_p999_ms_med": fmt(w["commit_p999_ns"] / 1e6, 3),
            "overflow_total": w["commit_overflow"],
            "logical_bytes_measured": r["logical_bytes"],
            "logical_bytes_estimated": 0,
            "block_bytes_measured": blk,
            "write_amp_med": fmt(r["write_amp"], 3),
            "notes": (
                f"enq_ns={p['enq_p50_ns']}/{p['enq_p99_ns']}/{p['enq_p999_ns']} max={p['enq_max_ns']}; "
                f"recover_rc={r['recover_rc']} retained={rec.get('valid_records')}/{w['committed']} (16-seg retention); "
                f"gov={r['governor_start']}->{r['governor_end']} throt={r['throttled_start']}->{r['throttled_end']} "
                f"temp={r['temp_start_c']}/{r['temp_peak_c']}/{r['temp_end_c']}C "
                f"tbw_1x_pct={100.0 * blk / TBW_ASSUMED_BYTES:.6f}%"
            ),
        })
    return rows


FIELDS = [
    "experiment", "mode", "status", "latency_kind", "evidence_type", "trials",
    "offered_evps_med", "enqueued_evps_med", "committed_evps_med",
    "committed_evps_min", "committed_evps_max", "drops_total",
    "commit_p50_ms_med", "commit_p99_ms_med", "commit_p999_ms_med",
    "write_ret_p50_ms_med", "write_ret_p99_ms_med", "write_ret_p999_ms_med",
    "fflush_p50_ms_med", "fflush_p99_ms_med", "fflush_p999_ms_med",
    "seal_max_ms_med",
    "overflow_total", "logical_bytes_measured", "logical_bytes_estimated",
    "block_bytes_measured", "write_amp_med", "pad_pct", "notes",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, required=True, help="dir containing e1/e1b/e2/e3/e4.jsonl")
    parser.add_argument("--f6-log", type=Path, help="saved Phase 4 GitHub Actions f6_trials.log")
    parser.add_argument("--out-csv", type=Path, default=Path("results/eval_summary.csv"))
    args = parser.parse_args()

    rows = build_rows(args.raw_dir, args.f6_log)
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    print(f"Wrote {len(rows)} rows to {args.out_csv}")


if __name__ == "__main__":
    main()
