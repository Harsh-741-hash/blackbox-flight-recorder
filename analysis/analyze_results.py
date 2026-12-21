#!/usr/bin/env python3
"""Aggregate benchmark JSONL records and an optional F6 CI log into results/eval_summary.csv
and export a sanitized public results/plot_data.json for clean-checkout plotting.

Evidence & statistics policy:
  - Raw JSONL files are never modified.
  - Reports per-run MEDIAN and [min, max] range across repetitions (never averages percentiles).
  - Evaluates histogram overflow per run using bb_hist_quantile()'s rank calculation
    (target = max(1, int(q * count)); censored if target > count - overflow_count or val >= 2^32 ns).
  - Never reports an overflow fallback max_ns as an exact percentile.
  - Preserves valid in-range percentiles and explicitly flags mixed-censoring aggregates.
  - Separates measured logical bytes, reconstructed/estimated logical bytes, and measured block-layer bytes.
  - Explicitly labels latency_kind: durable_commit vs write_return_only vs flush_return_only.
  - Explicitly labels experiment status: completed, timeout_60s_saturated, skipped_budget_protection, ci_f6_run_50705863922.
  - Byte columns ending in _total are sums across trials. lost_acked holds F6 losses; drops_total holds ring drops.
  - --v1-evidence rebuilds the archived v1.0 CSV byte for byte. --labeled-csv writes the same rows with current labels.
  - Clearly distinguishes Pi microSD ext4, Pi RAM/tmpfs, and CI dm-flakey evidence.
"""
import argparse
import csv
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
import statistics

RECORD_BYTES = 64
HIST_RANGE_LIMIT_NS = 1 << 32  # 4,294,967,296 ns = 4,294.967296 ms
HIST_RANGE_LIMIT_MS = HIST_RANGE_LIMIT_NS / 1e6
TBW_ASSUMED_BYTES = 40_000_000_000_000  # illustrative 40 TB assumed consumer microSD


def load_jsonl(path):
    p = Path(path)
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def parse_f6_ci_log(log_path):
    p = Path(log_path)
    trials = []
    seen = set()
    decoder = json.JSONDecoder()
    for number, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        # GitHub logs prepend timestamps and job labels to the JSON payload.
        start = line.find("{")
        if start < 0:
            continue
        try:
            record, _ = decoder.raw_decode(line, start)
        except json.JSONDecodeError as exc:
            if '"F6"' in line and '"case"' in line:
                raise ValueError(f"{p}:{number}: malformed F6 JSON") from exc
            continue
        if record.get("case") != "F6":
            continue
        where = f"{p}:{number}"
        mode = record.get("mode")
        if mode not in ("none", "batch100", "odirect", "naive"):
            raise ValueError(f"{where}: unsupported F6 mode {mode!r}")
        if (record.get("error") is not None or record.get("passed") is False
                or record.get("status") in ("failed", "error", "timeout")):
            raise ValueError(f"{where}: failed F6 trial")
        # Single-trial excerpts may omit identifiers. Never count an identical
        # excerpt twice, even when its JSON keys have been reordered.
        if "trial" in record:
            if type(record["trial"]) is not int or type(record.get("seed", 0)) is not int:
                raise ValueError(f"{where}: invalid F6 identity")
            identity = (mode, record.get("seed"), record["trial"])
        else:
            identity = json.dumps(record, sort_keys=True)
        if identity in seen:
            raise ValueError(f"{where}: duplicate F6 trial")
        seen.add(identity)
        trials.append(record)
    if not trials:
        raise ValueError(f"No F6 trials found in {p}")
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


def quantile_overflowed(value_ns, q, count=None, overflow_count=None):
    """Determine whether a single run's quantile estimate is overflow-censored.

    Follows include/latency_hist.h::bb_hist_quantile():
      - target = max(1, int(q * count))
      - lands in overflow iff target > (count - overflow_count)
      - also censored if value_ns >= BB_HIST_RANGE_LIMIT (2^32 ns), which handles
        legacy JSONL sub-histograms (e.g., write_ret) where overflow_count was omitted.
    """
    if value_ns is None:
        return False
    if count is not None and overflow_count is not None and count > 0:
        target = int(q * float(count))
        if target == 0:
            target = 1
        in_range = max(0, int(count) - int(overflow_count))
        if target > in_range:
            return True
    return int(value_ns) >= HIST_RANGE_LIMIT_NS


def classify_quantile_series(entries):
    """Aggregate per-run quantile dicts into (value_ms_or_None, status_str).

    Each entry is {"value_ns": int|None, "q": float, "count": int|None,
                   "overflow_count": int|None, "max_ns": int|None}.

    Status values (machine-readable):
      - ""                      : not applicable / no data
      - "in_range"              : all runs in histogram range [0, 2^32) ns
      - "overflow_censored"     : all runs overflowed; value_ms left empty (lower bound is 4294.967 ms)
      - "mixed_XofN_overflow"   : some runs in range and some overflowed.
                                  If the true order-statistic median is strictly determined by
                                  in-range values (e.g. 2/3 in-range, 1/3 >= 2^32 ns), return that
                                  exact median; otherwise leave value_ms empty.
    """
    present = [e for e in entries if e.get("value_ns") is not None]
    if not present:
        return None, ""
    n = len(present)
    in_range_vals = []
    ovf_count = 0
    for e in present:
        is_ovf = quantile_overflowed(
            e["value_ns"], e["q"], e.get("count"), e.get("overflow_count")
        )
        if is_ovf:
            ovf_count += 1
        else:
            in_range_vals.append(e["value_ns"] / 1e6)

    median = censored_median(in_range_vals, ovf_count)
    if ovf_count == 0:
        return median, "in_range"
    if ovf_count == n:
        return None, "overflow_censored"
    return median, f"mixed_{ovf_count}of{n}_overflow"


def censored_median(measured, overflow):
    """An exact median needs both central ranks below the histogram ceiling."""
    n = len(measured) + overflow
    if len(measured) <= n // 2:
        return None
    ordered = sorted(measured)
    return (ordered[(n - 1) // 2] + ordered[n // 2]) / 2


def has_plot_data(data):
    return any(data.get(key) for key in ("e1", "e1b", "e2", "f6", "e4_samples"))


def _e1_series(sub, val_key, q, count_key=None, ovf_key=None, max_key=None):
    out = []
    for r in sub:
        w = r["writer"]
        out.append({
            "value_ns": w.get(val_key),
            "q": q,
            "count": w.get(count_key) if count_key else None,
            "overflow_count": w.get(ovf_key) if ovf_key else None,
            "max_ns": w.get(max_key) if max_key else None,
        })
    return out


def completed_e1(record):
    return (record.get("writer") is not None and not record.get("error")
            and record.get("status", "completed") == "completed")


def e1_attempts(raw_dir, state):
    """Include runner failures that occurred before the JSONL append."""
    attempts = load_jsonl(Path(raw_dir) / "e1.jsonl")
    logged = {r["run_id"]: r for r in attempts if "run_id" in r and not completed_e1(r)}
    for failure in state.get("failed_runs", []):
        run_id = failure["run_id"]
        match = re.fullmatch(r"E1-(.+)-r[0-9]+", run_id)
        if not match:
            continue
        if run_id in logged:
            # Prefer the recorded estimate to the runner's reserved budget.
            row = logged.pop(run_id)
            if row.get("block_bytes") is None:
                row["block_bytes"] = failure.get("block_bytes")
            if "logical_bytes" not in row and "logical_bytes_estimated" not in row:
                row["logical_bytes_estimated"] = failure["logical_bytes_estimated"]
        else:
            attempts.append(dict(failure, mode_id=match.group(1)))
    return attempts


def storage_evidence(records):
    labels = {"card_ext4": "pi_microsd_ext4", "tmpfs": "pi_tmpfs"}
    kinds = {labels.get(r.get("storage"), "unknown") for r in records}
    if len(kinds) > 1:
        return "mixed"
    return next(iter(kinds), "unknown")


def duration_label(record):
    # Older E4 records store the requested duration only in the producer argv.
    duration = record.get("duration_req_s")
    cmd = record.get("producer_cmd") or []
    if duration is None and "--duration" in cmd:
        pos = cmd.index("--duration") + 1
        if pos < len(cmd):
            duration = cmd[pos]
    return f"{duration}s" if duration is not None else "unknown-duration"


def soak_label(record):
    stress = "unknown-stress"
    if "stress_cmd" in record:
        stress = "stress" if record["stress_cmd"] else "no-stress"
    return f"soak-{duration_label(record)}-{stress}"


def build_rows(raw_dir, f6_log=None, *, v1=False):
    rows = []
    state_path = Path(raw_dir) / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {"completed_runs": {}}

    # ---- E1 ----
    e1 = e1_attempts(raw_dir, state)
    modes = []
    for r in e1:
        if r["mode_id"] not in modes:
            modes.append(r["mode_id"])
    for m in modes:
        attempts = [r for r in e1 if r["mode_id"] == m]
        sub = [r for r in attempts if completed_e1(r)]
        failed = [r for r in attempts if not completed_e1(r)]
        estimated = sum(r.get("logical_bytes_estimated", r.get("logical_bytes", 0))
                        for r in failed)
        block_total = sum(r.get("block_bytes") or 0 for r in attempts)
        unknown = sum(r.get("block_bytes") is None or bool(r.get("block_unknown"))
                      for r in attempts)
        block_note = (f"; known block bytes only ({unknown} unknown)" if unknown else "")
        if not sub:
            sub = attempts
            wamp = [r["write_amp"] for r in sub if r.get("write_amp") is not None]
            rows.append({
                "experiment": "E1",
                "mode": m,
                "status": sub[0].get("status", "incomplete"),
                "latency_kind": "n/a",
                "evidence_type": storage_evidence(attempts),
                "trials": len(attempts),
                "hist_range_limit_ms": fmt(HIST_RANGE_LIMIT_MS, 3),
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": estimated,
                "block_bytes_measured": block_total,
                "write_amp_med": fmt(med(wamp), 1),
                "notes": (
                    "INCOMPLETE 60s timeout; logical_bytes (~1.2 MB) from du -sh; "
                    "~255.4x write amp is an estimate from this incomplete trial, not steady-state; "
                    "r1/r2 skipped under approved 5.00 GB budget protection"
                ) if v1 else "Incomplete trial. No steady-state latency data." + block_note,
            })
            continue
        reps = f"{len(sub)} rep" + ("s" if len(sub) != 1 else "")
        w_evps = [r["writer"]["committed_evps"] for r in sub]
        p_off = [r["producer"]["offered"] / max(r["producer"]["elapsed_s"], 1e-9) for r in sub]
        p_enq = [r["producer"]["enqueued"] / max(r["producer"]["elapsed_s"], 1e-9) for r in sub]
        drops = [r["producer"]["dropped"] for r in sub]
        log_b = [r["logical_bytes"] for r in sub]
        wamp = [r["write_amp"] for r in sub if r.get("write_amp") is not None]

        c50 = c99 = c999 = None
        c50_s = c99_s = c999_s = ""
        wr50 = wr99 = wr999 = None
        wr50_s = wr99_s = wr999_s = ""
        fl50 = fl99 = fl999 = None
        fl50_s = fl99_s = fl999_s = ""
        c_max_med = c_max_max = None
        fl_max_med = None
        ovf_runs = 0

        if m == "naive":
            fl50, fl50_s = classify_quantile_series(_e1_series(sub, "fflush_p50_ns", 0.50, "committed", "fflush_overflow", "fflush_max_ns"))
            fl99, fl99_s = classify_quantile_series(_e1_series(sub, "fflush_p99_ns", 0.99, "committed", "fflush_overflow", "fflush_max_ns"))
            fl999, fl999_s = classify_quantile_series(_e1_series(sub, "fflush_p999_ns", 0.999, "committed", "fflush_overflow", "fflush_max_ns"))
            ovf = [r["writer"]["fflush_overflow"] for r in sub]
            ovf_runs = sum(1 for v in ovf if v > 0)
            fl_maxes = [r["writer"]["fflush_max_ns"] / 1e6 for r in sub if r["writer"].get("fflush_max_ns") is not None]
            fl_max_med = med(fl_maxes)
            seal = []
            pad_pct = 0.0
            note = f"per-run median ({reps}); naive reports fflush()-return latency only (weak ref, not durable)"
        elif m == "none":
            wr50, wr50_s = classify_quantile_series(_e1_series(sub, "write_ret_p50_ns", 0.50, "committed", "commit_overflow", "commit_max_ns"))
            wr99, wr99_s = classify_quantile_series(_e1_series(sub, "write_ret_p99_ns", 0.99, "committed", "commit_overflow", "commit_max_ns"))
            wr999, wr999_s = classify_quantile_series(_e1_series(sub, "commit_p999_ns", 0.999, "committed", "commit_overflow", "commit_max_ns"))
            ovf = [r["writer"]["commit_overflow"] for r in sub]
            ovf_runs = sum(1 for v in ovf if v > 0)
            c_maxes = [r["writer"]["commit_max_ns"] / 1e6 for r in sub if r["writer"].get("commit_max_ns") is not None]
            c_max_med = med(c_maxes)
            c_max_max = max(c_maxes) if c_maxes else None
            seal = [r["writer"]["seal_max_ns"] / 1e6 for r in sub]
            tot_recs = sum(r["writer"]["committed"] + r["writer"]["pad_records"] for r in sub)
            tot_pad = sum(r["writer"]["pad_records"] for r in sub)
            pad_pct = (100.0 * tot_pad / tot_recs) if tot_recs > 0 else 0.0
            note = f"per-run median ({reps}); write-return only (not durable on power loss); durable commit fields left empty"
        else:
            c50, c50_s = classify_quantile_series(_e1_series(sub, "commit_p50_ns", 0.50, "committed", "commit_overflow", "commit_max_ns"))
            c99, c99_s = classify_quantile_series(_e1_series(sub, "commit_p99_ns", 0.99, "committed", "commit_overflow", "commit_max_ns"))
            c999, c999_s = classify_quantile_series(_e1_series(sub, "commit_p999_ns", 0.999, "committed", "commit_overflow", "commit_max_ns"))
            wr50, wr50_s = classify_quantile_series(_e1_series(sub, "write_ret_p50_ns", 0.50, "committed"))
            wr99, wr99_s = classify_quantile_series(_e1_series(sub, "write_ret_p99_ns", 0.99, "committed"))
            ovf = [r["writer"]["commit_overflow"] for r in sub]
            ovf_runs = sum(1 for v in ovf if v > 0)
            c_maxes = [r["writer"]["commit_max_ns"] / 1e6 for r in sub if r["writer"].get("commit_max_ns") is not None]
            c_max_med = med(c_maxes)
            c_max_max = max(c_maxes) if c_maxes else None
            seal = [r["writer"]["seal_max_ns"] / 1e6 for r in sub]
            tot_recs = sum(r["writer"]["committed"] + r["writer"]["pad_records"] for r in sub)
            tot_pad = sum(r["writer"]["pad_records"] for r in sub)
            pad_pct = (100.0 * tot_pad / tot_recs) if tot_recs > 0 else 0.0
            if ovf_runs > 0:
                note = (
                    f"per-run median ({reps}); histogram overflow in {ovf_runs}/{len(sub)} runs "
                    f"(limit={HIST_RANGE_LIMIT_MS:.3f} ms); censored percentiles left empty; see commit_max_ms_* and *_status"
                )
            else:
                note = f"per-run median ({reps}); seal spike reported separately"

        if failed:
            note += f"; {len(sub)} completed, {len(failed)} incomplete; writes include all attempts"
        rows.append({
            "experiment": "E1",
            "mode": m,
            "status": "partial" if failed else "completed",
            "latency_kind": latency_kind_for(m),
            "evidence_type": storage_evidence(attempts),
            "trials": len(attempts),
            "hist_range_limit_ms": fmt(HIST_RANGE_LIMIT_MS, 3),
            "offered_evps_med": fmt(med(p_off), 1),
            "enqueued_evps_med": fmt(med(p_enq), 1),
            "committed_evps_med": fmt(med(w_evps), 1),
            "committed_evps_min": fmt(min(w_evps), 1),
            "committed_evps_max": fmt(max(w_evps), 1),
            "drops_total": sum(drops),
            "commit_p50_ms_med": fmt(c50, 3),
            "commit_p50_status": c50_s,
            "commit_p99_ms_med": fmt(c99, 3),
            "commit_p99_status": c99_s,
            "commit_p999_ms_med": fmt(c999, 3),
            "commit_p999_status": c999_s,
            "commit_max_ms_med": fmt(c_max_med, 3),
            "commit_max_ms_max": fmt(c_max_max, 3),
            "write_ret_p50_ms_med": fmt(wr50, 3),
            "write_ret_p50_status": wr50_s,
            "write_ret_p99_ms_med": fmt(wr99, 3),
            "write_ret_p99_status": wr99_s,
            "write_ret_p999_ms_med": fmt(wr999, 3),
            "write_ret_p999_status": wr999_s,
            "fflush_p50_ms_med": fmt(fl50, 3),
            "fflush_p50_status": fl50_s,
            "fflush_p99_ms_med": fmt(fl99, 3),
            "fflush_p99_status": fl99_s,
            "fflush_p999_ms_med": fmt(fl999, 3),
            "fflush_p999_status": fl999_s,
            "fflush_max_ms_med": fmt(fl_max_med, 3),
            "seal_max_ms_med": fmt(med(seal), 3),
            "overflow_total": sum(ovf),
            "commit_overflow_runs": ovf_runs,
            "logical_bytes_measured": sum(log_b),
            "logical_bytes_estimated": estimated,
            "block_bytes_measured": block_total,
            "write_amp_med": fmt(med(wamp), 3),
            "pad_pct": fmt(pad_pct, 2),
            "notes": note + block_note,
        })

    # ---- E1b ----
    for r in load_jsonl(Path(raw_dir) / "e1b.jsonl"):
        rows.append({
            "experiment": "E1b",
            "mode": f"{r['mode_id']}@{r['rate_req_evps']}",
            "status": "completed",
            "latency_kind": latency_kind_for(r["mode_id"]),
            "evidence_type": storage_evidence([r]),
            "trials": 1,
            "offered_evps_med": fmt(r["rate_req_evps"], 1),
            "enqueued_evps_med": fmt(r["producer"]["enqueued"] / max(r["producer"]["elapsed_s"], 1e-9), 1),
            "committed_evps_med": fmt(r["writer"]["committed_evps"], 1),
            "drops_total": r["producer"]["dropped"],
            "logical_bytes_measured": r["logical_bytes"],
            "logical_bytes_estimated": 0,
            "block_bytes_measured": r["block_bytes"],
            "write_amp_med": fmt(r["write_amp"], 3),
            "notes": f"{duration_label(r)} short burst ramp (not indefinite steady-state); writer_elapsed_s={r['writer']['elapsed_s']}",
        })
    for rate in (5000, 10000, 20000):
        rid = f"E1b-fsync-batch1-{rate}"
        if state.get("completed_runs", {}).get(rid, {}).get("status") == "skipped_budget_protection":
            rows.append({
                "experiment": "E1b",
                "mode": f"fsync-batch1@{rate}",
                "status": "skipped_budget_protection",
                "latency_kind": "n/a",
                "evidence_type": "pi_microsd_ext4" if v1 else "not_run",
                "trials": 0,
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": 0,
                "block_bytes_measured": 0,
                "notes": ("intentionally skipped (approved budget protection after E1 fsync-batch1 timeout)"
                          if v1 else "Skipped to stay within the write budget."),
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
        evidence = storage_evidence([r])
        is_card = evidence == "pi_microsd_ext4"
        recon = reconstruct_e3_logical(case, r.get("trials", [])) if is_card else 0
        old_est = r.get("logical_bytes_est", 0)
        rows.append({
            "experiment": "E3",
            "mode": case,
            "status": "completed",
            "latency_kind": "n/a",
            "evidence_type": evidence,
            "trials": r["executed_trials"],
            "logical_bytes_measured": 0,
            "logical_bytes_estimated": recon,
            "block_bytes_measured": r.get("block_bytes", 0),
            "notes": (
                f"rc={r['rc']} elapsed_s={r['wall_elapsed_s']}; "
                f"reconstructed_logical_lower_bound={recon} B (old_proj={old_est} B)"
                if is_card else f"rc={r['rc']} elapsed_s={r['wall_elapsed_s']}; "
                + ("tmpfs fixture" if evidence == "pi_tmpfs" else "unknown storage")
            ),
        })

    # ---- F6 ----
    if f6_log:
        source = "Phase 4 commit 76b5001 CI run 50705863922; " if v1 else ""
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
                "status": "reused_ci_phase4" if v1 else "observed_trials",
                "latency_kind": "n/a",
                "evidence_type": "ci_dm_flakey_ext4",
                "trials": len(sub),
                "drops_total": lost_pre,
                "logical_bytes_measured": 0,
                "logical_bytes_estimated": 0,
                "block_bytes_measured": 0,
                "notes": f"{source}lost_pre_drop_sum={lost_pre} dups={dups} bad={bad} oracle_range=[{min(t['oracle'] for t in sub)}..{max(t['oracle'] for t in sub)}]",
            })

    # ---- E4 ----
    for r in load_jsonl(Path(raw_dir) / "e4.jsonl"):
        w = r["writer"]
        p = r["producer"]
        rec = r.get("recover") or {}
        blk = r["block_bytes"]
        retention = " (16-seg retention)" if v1 else ""
        wear = (f" tbw_1x_pct={100.0 * blk / TBW_ASSUMED_BYTES:.6f}%"
                if r.get("storage") == "card_ext4" else "")
        c50, c50_s = classify_quantile_series([{"value_ns": w.get("commit_p50_ns"), "q": 0.50, "count": w.get("committed"), "overflow_count": w.get("commit_overflow"), "max_ns": w.get("commit_max_ns")}])
        c99, c99_s = classify_quantile_series([{"value_ns": w.get("commit_p99_ns"), "q": 0.99, "count": w.get("committed"), "overflow_count": w.get("commit_overflow"), "max_ns": w.get("commit_max_ns")}])
        c999, c999_s = classify_quantile_series([{"value_ns": w.get("commit_p999_ns"), "q": 0.999, "count": w.get("committed"), "overflow_count": w.get("commit_overflow"), "max_ns": w.get("commit_max_ns")}])
        c_max_ms = (w["commit_max_ns"] / 1e6) if w.get("commit_max_ns") is not None else None
        rows.append({
            "experiment": "E4",
            "mode": soak_label(r),
            "status": "completed",
            "latency_kind": "durable_commit",
            "evidence_type": storage_evidence([r]),
            "trials": 1,
            "hist_range_limit_ms": fmt(HIST_RANGE_LIMIT_MS, 3),
            "offered_evps_med": fmt(p["offered"] / max(p["elapsed_s"], 1e-9), 1),
            "enqueued_evps_med": fmt(p["enqueued"] / max(p["elapsed_s"], 1e-9), 1),
            "committed_evps_med": fmt(w["committed_evps"], 1),
            "drops_total": p["dropped"],
            "commit_p50_ms_med": fmt(c50, 3),
            "commit_p50_status": c50_s,
            "commit_p99_ms_med": fmt(c99, 3),
            "commit_p99_status": c99_s,
            "commit_p999_ms_med": fmt(c999, 3),
            "commit_p999_status": c999_s,
            "commit_max_ms_med": fmt(c_max_ms, 3),
            "commit_max_ms_max": fmt(c_max_ms, 3),
            "overflow_total": w["commit_overflow"],
            "commit_overflow_runs": 1 if w.get("commit_overflow", 0) > 0 else 0,
            "logical_bytes_measured": r["logical_bytes"],
            "logical_bytes_estimated": 0,
            "block_bytes_measured": blk,
            "write_amp_med": fmt(r["write_amp"], 3),
            "notes": (
                f"enq_ns={p['enq_p50_ns']}/{p['enq_p99_ns']}/{p['enq_p999_ns']} max={p['enq_max_ns']}; "
                f"recover_rc={r['recover_rc']} retained={rec.get('valid_records')}/{w['committed']}{retention}; "
                f"gov={r['governor_start']}->{r['governor_end']} throt={r['throttled_start']}->{r['throttled_end']} "
                f"temp={r['temp_start_c']}/{r['temp_peak_c']}/{r['temp_end_c']}C{wear}"
            ),
        })
    return rows


def export_plot_data(raw_dir, f6_log=None, *, v1=False):
    """Export a compact, sanitized, tracked JSON dataset for clean-checkout plotting."""
    raw_dir = Path(raw_dir)
    e1_raw = load_jsonl(raw_dir / "e1.jsonl")
    e1b_raw = load_jsonl(raw_dir / "e1b.jsonl")
    e2_raw = load_jsonl(raw_dir / "e2.jsonl")
    e4_raw = load_jsonl(raw_dir / "e4.jsonl")
    f6_raw = parse_f6_ci_log(f6_log) if f6_log else []

    e1_out = []
    for r in e1_raw:
        if not completed_e1(r):
            continue
        w = r["writer"]
        m = r["mode_id"]
        if m == "naive":
            val_key, ovf_key, max_key = "fflush_p99_ns", "fflush_overflow", "fflush_max_ns"
        elif m == "none":
            val_key, ovf_key, max_key = "write_ret_p99_ns", "commit_overflow", "commit_max_ns"
        else:
            val_key, ovf_key, max_key = "commit_p99_ns", "commit_overflow", "commit_max_ns"
        p99_ns = w.get(val_key)
        p99_ovf = quantile_overflowed(p99_ns, 0.99, w.get("committed"), w.get(ovf_key))
        e1_out.append({
            "mode_id": m,
            "committed_evps": w["committed_evps"],
            "latency_kind": latency_kind_for(m),
            "p99_ms": round(p99_ns / 1e6, 3) if p99_ns is not None else None,
            "p99_overflow": bool(p99_ovf),
            "max_ms": round(w[max_key] / 1e6, 3) if w.get(max_key) is not None else None,
            "overflow_count": int(w.get(ovf_key, 0)),
        })

    e1b_out = [
        {
            "mode_id": r["mode_id"],
            "rate_req_evps": r["rate_req_evps"],
            "committed_evps": r["writer"]["committed_evps"],
        }
        for r in e1b_raw
    ]

    e2_out = None
    if e2_raw:
        d = e2_raw[0]["result"]
        e2_out = {
            "sw_mbps": d["sw_mbps"],
            "hw_mbps": d["hw_mbps"],
            "sw_ns_per_rec": d["sw_ns_per_rec"],
            "hw_ns_per_rec": d["hw_ns_per_rec"],
            "speedup": d["speedup"],
            "parity_ok": bool(d["parity_ok"]),
        }

    f6_summary = []
    if f6_raw:
        for m in ("none", "naive", "batch100", "odirect"):
            sub = [t for t in f6_raw if t["mode"] == m]
            if sub:
                f6_summary.append({
                    "mode": m,
                    "trials": len(sub),
                    "lost_pre_drop_sum": sum(t["lost_pre_drop"] for t in sub),
                    "duplicates_sum": sum(t["duplicates"] for t in sub),
                    "bad_records_sum": sum(t["bad_records"] for t in sub),
                })

    e4_samples = []
    if e4_raw:
        for s in e4_raw[0].get("samples", []):
            e4_samples.append({
                "t_s": s["t_s"],
                "temp_c": s["temp_c"],
                "block_bytes_so_far": s["block_bytes_so_far"],
            })

    return {
        "schema_version": 1,
        "hist_range_limit_ms": round(HIST_RANGE_LIMIT_MS, 6),
        "provenance": {
            "e1_e1b_e2_e4": "Raspberry Pi 5 microSD ext4 (E2 RAM only); Phase 5 accepted evidence",
            "f6": "GitHub Actions ubuntu-latest ext4 dm-flakey drop_writes; commit 76b5001 run 50705863922",
            "deviations": "E1 fsync-batch1 r0 timed out at 60s; r1/r2 and E1b skipped under 5.00 GB budget protection",
        } if v1 else {},
        "e1": e1_out,
        "e1b": e1b_out,
        "e2": e2_out,
        "f6": f6_summary,
        "e4_samples": e4_samples,
    }


FIELDS = [
    "experiment", "mode", "status", "latency_kind", "evidence_type", "trials",
    "hist_range_limit_ms",
    "offered_evps_med", "enqueued_evps_med", "committed_evps_med",
    "committed_evps_min", "committed_evps_max", "drops_total",
    "commit_p50_ms_med", "commit_p50_status",
    "commit_p99_ms_med", "commit_p99_status",
    "commit_p999_ms_med", "commit_p999_status",
    "commit_max_ms_med", "commit_max_ms_max",
    "write_ret_p50_ms_med", "write_ret_p50_status",
    "write_ret_p99_ms_med", "write_ret_p99_status",
    "write_ret_p999_ms_med", "write_ret_p999_status",
    "fflush_p50_ms_med", "fflush_p50_status",
    "fflush_p99_ms_med", "fflush_p99_status",
    "fflush_p999_ms_med", "fflush_p999_status",
    "fflush_max_ms_med",
    "seal_max_ms_med",
    "overflow_total", "commit_overflow_runs",
    "logical_bytes_measured", "logical_bytes_estimated",
    "block_bytes_measured", "write_amp_med", "pad_pct", "notes",
]


# Column names in new reports. FIELDS keeps the archived v1.0 layout for the evidence check.
RENAMED = {
    "logical_bytes_measured": "logical_bytes_measured_total",
    "block_bytes_measured": "block_bytes_measured_total",
}
CURRENT_FIELDS = [RENAMED.get(name, name) for name in FIELDS]
CURRENT_FIELDS.insert(CURRENT_FIELDS.index("drops_total") + 1, "lost_acked")

CARD_WEAR = "skipped to limit card wear (5 GB block-write cap)"
RELABELED_NOTES = (
    ("skipped under approved 5.00 GB budget protection", CARD_WEAR),
    ("intentionally skipped (approved budget protection after E1 fsync-batch1 timeout)",
     f"{CARD_WEAR} after E1 fsync-batch1 timeout"),
    ("Phase 4 commit", "commit"),
)


def current_schema(rows):
    """Relabel rows for new reports. Every measured value is copied unchanged."""
    out = []
    for row in rows:
        new = {RENAMED.get(key, key): value for key, value in row.items()}
        if row.get("experiment") == "F6":
            # F6 counts acknowledged records that were lost, not ring drops.
            new["lost_acked"] = new.pop("drops_total", "")
        if new.get("status") == "reused_ci_phase4":
            new["status"] = "ci_f6_run_50705863922"
        for old, text in RELABELED_NOTES:
            new["notes"] = new.get("notes", "").replace(old, text)
        out.append(new)
    return out


def csv_text(rows, fields):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def is_v1_dataset(data):
    """Only the published dataset can use the original run-specific captions."""
    canonical = json.dumps(data, sort_keys=True).encode()
    return hashlib.sha256(canonical).hexdigest() == (
        "8b4ae5b5abe56b3f36791113631fe30713e93a446c19bf353dde4c08e5b3e305"
    )


def validate_paths(raw_dir, f6_log, outputs):
    inputs = [raw_dir / name for name in (
        "e1.jsonl", "e1b.jsonl", "e2.jsonl", "e3.jsonl", "e4.jsonl", "state.json"
    )]
    if f6_log:
        inputs.append(f6_log)
    for path in outputs:
        target = path.resolve()
        for other in inputs:
            if (target == other.resolve() or
                    (path.exists() and other.exists() and path.samefile(other))):
                raise ValueError(f"Conflicting report paths: {path} and {other}")
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Expected a regular output file: {path}")
        if any(target in other.resolve().parents or other.resolve() in target.parents
               for other in outputs if other != path):
            raise ValueError("An output file cannot also be an output directory")
        inputs.append(path)


def write_reports(reports):
    """Stage all reports before replacement. Each rename is atomic on its filesystem."""
    staged = []
    try:
        for path, content in reports:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
            ) as stream:
                staged.append((Path(stream.name), path))
                stream.write(content)
        for temporary, path in staged:
            os.replace(temporary, path)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", type=Path, required=True, help="dir containing e1/e1b/e2/e3/e4.jsonl")
    parser.add_argument("--f6-log", type=Path, help="saved GitHub Actions f6_trials.log")
    parser.add_argument("--out-csv", type=Path, default=Path("results/eval_summary.csv"))
    parser.add_argument("--out-plot-data", type=Path, help="optional path to write sanitized plot_data.json")
    parser.add_argument("--v1-evidence", action="store_true",
                        help="rebuild the archived v1.0 reports and check them byte for byte")
    parser.add_argument("--labeled-csv", type=Path,
                        help="with --v1-evidence, also write the rows with current column names and labels")
    args = parser.parse_args()
    if args.labeled_csv and not args.v1_evidence:
        parser.error("--labeled-csv requires --v1-evidence")
    if not args.raw_dir.is_dir():
        parser.error(f"Raw input directory not found: {args.raw_dir}")
    try:
        outputs = [path for path in (args.out_csv, args.out_plot_data, args.labeled_csv) if path]
        validate_paths(args.raw_dir, args.f6_log, outputs)
        rows = build_rows(args.raw_dir, args.f6_log, v1=args.v1_evidence)
        if not rows:
            parser.error("No benchmark results found")
        if args.out_plot_data or args.v1_evidence:
            pdata = export_plot_data(args.raw_dir, args.f6_log, v1=args.v1_evidence)
            if not has_plot_data(pdata):
                parser.error("No plottable measurements found")
            if args.v1_evidence and not is_v1_dataset(pdata):
                parser.error("inputs do not reproduce the v1.0 plot dataset")
    except (OSError, ValueError, KeyError) as exc:
        parser.error(f"Invalid benchmark input: {exc}")

    labeled = csv_text(current_schema(rows), CURRENT_FIELDS)
    summary = csv_text(rows, FIELDS) if args.v1_evidence else labeled
    # E3 and other CSV-only fields are absent from the plot dataset.
    if args.v1_evidence and hashlib.sha256(summary.encode()).hexdigest() != (
        "9ddb493c23f3ada27861fd68d4e3a68a624588a999343d564f503484f26d23cf"
    ):
        parser.error("inputs do not reproduce the v1.0 CSV summary")
    reports = [(args.out_csv, summary)]
    if args.labeled_csv:
        reports.append((args.labeled_csv, labeled))
    if args.out_plot_data:
        reports.append((args.out_plot_data, json.dumps(pdata, indent=2) + "\n"))
    try:
        write_reports(reports)
    except OSError as exc:
        parser.error(f"Cannot write reports: {exc}")
    print(f"Wrote {len(rows)} rows to {args.out_csv}")
    if args.out_plot_data:
        print(f"Wrote public plot dataset to {args.out_plot_data}")


if __name__ == "__main__":
    main()
