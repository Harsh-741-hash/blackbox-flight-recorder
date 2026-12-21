#!/usr/bin/env python3
"""Benchmark campaign runner (E1, E1b, E2, E3 [F1-F5], E4).

Enforces cumulative write protection:
  - Logical write cap:              2,000,000,000 bytes (2.00 GB decimal)
  - Block-layer hard abort limit:   5,000,000,000 bytes (5.00 GB decimal) from /sys/block/mmcblk0/stat
  - F6 remains assigned to Linux CI (Option B) and is never run on the Pi.

All raw logs, state.json, and intermediate metadata go to --out-dir (default: /tmp/bb_benchmark_results,
tmpfs) so logging overhead does not add microSD writes.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import signal
import struct
import subprocess as sp
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "build"
RAM = Path("/dev/shm")

LOGICAL_CAP_BYTES = 2_000_000_000
BLOCK_HARD_ABORT_BYTES = 5_000_000_000
SECTOR_BYTES = 512
RECORD_BYTES = 64

DEFAULT_BLOCK_STAT = Path("/sys/block/mmcblk0/stat")
DEFAULT_GOV_PATH = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
DEFAULT_TEMP_PATH = Path("/sys/class/thermal/thermal_zone0/temp")
DEFAULT_SEED = 20261221

# E1 matrix: (mode_id, writer_role, cli_mode, sync_ms, batch, rate_evps, duration_s, reps, est_pad_mb)
E1_MATRIX = [
    ("none",             "writer",       "none",            100, 64, 50_000, 10, 3, 0.0),
    ("fdatasync-100ms",  "writer",       "fdatasync-batch", 100, 64, 50_000, 10, 3, 0.0),
    ("fdatasync-10ms",   "writer",       "fdatasync-batch",  10, 64, 50_000, 10, 3, 0.0),
    ("fsync-batch64",    "writer",       "fsync-every",      10, 64, 50_000, 10, 3, 0.0),
    ("fsync-batch1",     "writer",       "fsync-every",      10,  1,  5_000, 10, 3, 0.0),
    ("odirect-10ms",     "writer",       "odirect",          10, 64, 50_000, 10, 3, 6.1),
    ("naive",            "naive_writer", "naive",             0, 64, 50_000, 10, 3, 0.0),
]

# E1b matrix: (mode_id, cli_mode, sync_ms, batch, rates, step_s, est_pad_mb)
E1B_MATRIX = [
    ("none",             "none",            100, 64, [50_000, 100_000, 200_000], 2, 0.0),
    ("fdatasync-100ms",  "fdatasync-batch", 100, 64, [50_000, 100_000, 200_000], 2, 0.0),
    ("fdatasync-10ms",   "fdatasync-batch",  10, 64, [50_000, 100_000, 200_000], 2, 0.0),
    ("fsync-batch64",    "fsync-every",      10, 64, [50_000, 100_000, 200_000], 2, 0.0),
    ("fsync-batch1",     "fsync-every",      10,  1, [5_000,  10_000,  20_000],  2, 0.0),
    ("odirect-10ms",     "odirect",          10, 64, [50_000, 100_000, 200_000], 2, 1.2),
]

# E3 counts on Pi (F2/F3/F3b in /dev/shm -> 0 B card; F1/F4/F5 on card)
E3_CASES = [
    ("F1",  100, 320_000_000 + 20_500_000),  # 5 modes x 20 trials x 10k x 64 B x 5 s + ~20.5 MB odirect PAD
    ("F2",   50, 0),
    ("F3",   50, 0),
    ("F3b",  20, 0),
    ("F4",    5, 104_857_600),               # 5 x 20 segs x 1 MiB
    ("F5",    5,  20_971_520),               # 5 x <= 4 MiB ring drain
]

E4_CONFIG = {
    "rate_evps": 10_000,
    "duration_s": 600,
    "mode": "fdatasync-batch",
    "sync_ms": 100,
    "batch": 64,
    "prod_cpu": 0,
    "writer_cpu": 1,
    "stress_cpus": "2,3",
    "projected_logical_bytes": 10_000 * RECORD_BYTES * 600,  # 384,000,000 B
}


class BudgetAbort(RuntimeError):
    pass


class GuardError(RuntimeError):
    pass


def utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def read_sectors_written(stat_path=DEFAULT_BLOCK_STAT):
    """Read Linux block stat field 7 (1-indexed: sectors written, 512 B/sector)."""
    p = Path(stat_path)
    if not p.is_file():
        raise GuardError(f"block stat file missing: {p}")
    text = p.read_text(encoding="utf-8").strip()
    fields = text.split()
    if len(fields) < 11:
        raise GuardError(f"malformed block stat ({len(fields)} fields): {text!r}")
    try:
        sectors = int(fields[6])
    except ValueError as exc:
        raise GuardError(f"non-integer sectors_written in {p}: {fields[6]!r}") from exc
    if sectors < 0:
        raise GuardError(f"negative sectors_written in {p}: {sectors}")
    return sectors


def compute_block_delta_bytes(before_sectors, after_sectors):
    if after_sectors < before_sectors:
        raise GuardError(f"block counter rollback detected: {after_sectors} < {before_sectors}")
    return (after_sectors - before_sectors) * SECTOR_BYTES


def verify_card_filesystem(data_dir, expected_device="mmcblk0", allow_tmpfs=False):
    """Ensure card-backed experiments are NOT accidentally running on tmpfs/ramfs."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    fstype = sp.check_output(["findmnt", "-no", "FSTYPE", "-T", str(data_dir)], text=True, timeout=5).strip()
    source = sp.check_output(["findmnt", "-no", "SOURCE", "-T", str(data_dir)], text=True, timeout=5).strip()
    if allow_tmpfs:
        return {"fstype": fstype, "source": source}
    if fstype in ("tmpfs", "ramfs", "devtmpfs"):
        raise GuardError(f"refusing to label {fstype} ({data_dir}) as microSD performance")
    if expected_device and expected_device not in source:
        raise GuardError(f"expected device containing {expected_device!r} for {data_dir}, got {source!r}")
    return {"fstype": fstype, "source": source}


def read_text_opt(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_temp_c(temp_path=DEFAULT_TEMP_PATH):
    raw = read_text_opt(temp_path)
    if raw is None:
        return None
    try:
        return round(int(raw) / 1000.0, 2)
    except ValueError:
        return None


def read_throttled():
    if not shutil.which("vcgencmd"):
        return None
    try:
        return sp.check_output(["vcgencmd", "get_throttled"], text=True, timeout=5).strip()
    except (OSError, sp.SubprocessError):
        return None


def read_ring_counters(ring_path):
    try:
        with Path(ring_path).open("rb") as f:
            data = f.read(200)
        if len(data) < 200:
            return None
        head = struct.unpack_from("<Q", data, 64)[0]
        tail = struct.unpack_from("<Q", data, 128)[0]
        dropped = struct.unpack_from("<Q", data, 192)[0]
        return {"head": head, "tail": tail, "dropped": dropped}
    except OSError:
        return None


def run_sync():
    sp.run(["sync"], check=True, timeout=60)


def git_commit_short():
    try:
        return sp.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                               text=True, stderr=sp.DEVNULL, timeout=5).strip()
    except (OSError, sp.SubprocessError):
        return "unknown"


def env_metadata():
    uname = os.uname()
    model = read_text_opt("/proc/device-tree/model")
    if model:
        model = model.replace("\x00", "").strip()
    try:
        gcc_ver = sp.check_output(["gcc", "--version"], text=True, timeout=5).splitlines()[0].strip()
    except (OSError, sp.SubprocessError, IndexError):
        gcc_ver = "unknown"
    return {
        "hostname": "redacted",
        "model": model or "unknown",
        "arch": uname.machine,
        "kernel": uname.release,
        "pagesize": os.sysconf("SC_PAGESIZE") if hasattr(os, "sysconf") else None,
        "gcc": gcc_ver,
        "python": sys.version.split()[0],
        "commit": git_commit_short(),
    }


def projected_budget():
    e1_log = sum(r * d * RECORD_BYTES * reps for _, _, _, _, _, r, d, reps, _ in E1_MATRIX)
    e1_pad = sum(int(p * 1_000_000) for *_, p in E1_MATRIX)
    e1b_log = sum(sum(rates) * step_s * RECORD_BYTES for _, _, _, _, rates, step_s, _ in E1B_MATRIX)
    e1b_pad = sum(int(p * 1_000_000) for *_, p in E1B_MATRIX)
    e3_total = sum(b for _, _, b in E3_CASES)
    e4_log = E4_CONFIG["projected_logical_bytes"]
    total = e1_log + e1_pad + e1b_log + e1b_pad + e3_total + e4_log
    return {
        "E1_logical_bytes": e1_log,
        "E1_pad_est_bytes": e1_pad,
        "E1b_logical_bytes": e1b_log,
        "E1b_pad_est_bytes": e1b_pad,
        "E2_bytes": 0,
        "E3_est_bytes": e3_total,
        "E4_logical_bytes": e4_log,
        "total_projected_bytes": total,
        "logical_cap_bytes": LOGICAL_CAP_BYTES,
        "block_hard_abort_bytes": BLOCK_HARD_ABORT_BYTES,
    }


class CampaignState:
    def __init__(self, state_path, stat_path=DEFAULT_BLOCK_STAT,
                 logical_cap=LOGICAL_CAP_BYTES, block_abort=BLOCK_HARD_ABORT_BYTES):
        self.path = Path(state_path)
        self.stat_path = Path(stat_path)
        self.logical_cap = logical_cap
        self.block_abort = block_abort
        self._active_run_id = None  # process-local only; never persisted across restart
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise GuardError(f"corrupt campaign state {self.path}: {exc}") from exc
            if not isinstance(raw, dict):
                raise GuardError(f"corrupt campaign state {self.path}: root must be object")
            raw.setdefault("logical_bytes_measured_cumulative", raw.get("logical_bytes_cumulative", 0))
            raw.setdefault("logical_bytes_estimated_cumulative", 0)
            raw.setdefault("completed_runs", {})
            raw.setdefault("pending_runs", {})
            raw.setdefault("failed_runs", [])
            raw.setdefault("unknown_block_runs", [])
            raw.setdefault("aborted", False)
            raw.setdefault("abort_reason", None)
            self._validate_schema(raw)
            self.data = raw
        else:
            self.data = {
                "created_utc": utc_now(),
                "logical_bytes_cumulative": 0,
                "logical_bytes_measured_cumulative": 0,
                "logical_bytes_estimated_cumulative": 0,
                "block_bytes_cumulative": 0,
                "completed_runs": {},
                "pending_runs": {},
                "failed_runs": [],
                "unknown_block_runs": [],
                "aborted": False,
                "abort_reason": None,
            }

    @staticmethod
    def _validate_schema(d):
        for k in ("logical_bytes_cumulative", "logical_bytes_measured_cumulative",
                  "logical_bytes_estimated_cumulative", "block_bytes_cumulative"):
            v = d.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise GuardError(f"invalid campaign counter {k}: {v!r}")
        for k in ("completed_runs", "pending_runs"):
            if not isinstance(d.get(k), dict):
                raise GuardError(f"invalid campaign field {k}: expected dict")
        for k in ("failed_runs", "unknown_block_runs"):
            if not isinstance(d.get(k), list):
                raise GuardError(f"invalid campaign field {k}: expected list")
        if not isinstance(d.get("aborted"), bool):
            raise GuardError(f"invalid campaign field aborted: {d.get('aborted')!r}")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        payload = json.dumps(self.data, indent=2)
        with tmp.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        tmp.replace(self.path)

    def is_done(self, run_id):
        return run_id in self.data["completed_runs"]

    def reserved_logical_bytes(self):
        return sum(int(v.get("projected_logical_bytes", 0)) for v in self.data.get("pending_runs", {}).values())

    def validate_ready(self, projected_bytes=0, extra_block_bytes=0, label="", active_run_id=None):
        """Single authoritative fail-closed safety gate shared by all card-backed entry points.
        When active_run_id is provided for runtime block monitoring, ONLY that exact
        process-local active reservation is allowed to remain pending."""
        self._validate_schema(self.data)
        if self.data.get("aborted"):
            raise BudgetAbort(f"campaign previously aborted: {self.data.get('abort_reason')}")
        if self.data.get("unknown_block_runs"):
            msg = (f"unresolved unknown block consumption in {self.data['unknown_block_runs']}; "
                   f"refusing further card-backed workloads ({label})")
            self.data["aborted"] = True
            self.data["abort_reason"] = msg
            self.save()
            raise BudgetAbort(msg)
        pending = self.data.get("pending_runs", {})
        used = self.data["logical_bytes_cumulative"]
        reserved = self.reserved_logical_bytes()
        if used + reserved + projected_bytes > self.logical_cap:
            msg = (f"projection exceeds logical cap for {label}: "
                   f"{used} + {reserved} (pending) + {projected_bytes} > {self.logical_cap}")
            self.data["aborted"] = True
            self.data["abort_reason"] = msg
            self.save()
            raise BudgetAbort(msg)
        if pending:
            is_authorized_active = (
                active_run_id is not None
                and active_run_id == self._active_run_id
                and set(pending.keys()) == {active_run_id}
            )
            if not is_authorized_active:
                msg = (f"unresolved pending_runs from prior interrupted execution: "
                       f"{sorted(pending.keys())}; explicit reconciliation required before {label}")
                self.data["aborted"] = True
                self.data["abort_reason"] = msg
                self.save()
                raise BudgetAbort(msg)
        total_blk = self.data["block_bytes_cumulative"] + extra_block_bytes
        if total_blk >= self.block_abort:
            msg = (f"block-layer hard abort limit reached ({label}): "
                   f"{total_blk} >= {self.block_abort}")
            self.data["block_bytes_cumulative"] = total_blk
            self.data["aborted"] = True
            self.data["abort_reason"] = msg
            self.save()
            raise BudgetAbort(msg)

    def reserve_run(self, run_id, projected_logical_bytes, sec_before=None):
        if run_id in self.data["pending_runs"]:
            raise BudgetAbort(f"duplicate pending reservation for {run_id}")
        if run_id in self.data["completed_runs"]:
            raise BudgetAbort(f"refusing to re-reserve already completed run {run_id}")
        self.validate_ready(projected_bytes=projected_logical_bytes, label=run_id)
        self.data["pending_runs"][run_id] = {
            "started_utc": utc_now(),
            "projected_logical_bytes": int(projected_logical_bytes),
            "sec_before": sec_before,
        }
        self._active_run_id = run_id
        self.save()

    def reconcile_pending(self, run_id, logical_bytes, block_bytes, record_file=None, as_completed=False):
        """Explicitly resolve a single pending reservation without double-counting."""
        if run_id not in self.data["pending_runs"]:
            raise ValueError(f"run_id not in pending_runs: {run_id}")
        if as_completed:
            self.record_run(run_id, logical_bytes, block_bytes, record_file or "reconciled")
        else:
            self.record_failed_run(
                run_id, "reconciled_incomplete",
                logical_bytes_est=logical_bytes,
                block_bytes=block_bytes,
                block_unknown=False,
                error="explicitly reconciled",
            )

    def check_projection(self, projected_bytes, label):
        self.validate_ready(projected_bytes=projected_bytes, label=label)

    def check_block_limit(self, extra_block_bytes=0, label="", active_run_id=None):
        self.validate_ready(extra_block_bytes=extra_block_bytes, label=label, active_run_id=active_run_id)

    def record_run(self, run_id, logical_bytes, block_bytes, record_file, logical_estimated=False):
        self.data["pending_runs"].pop(run_id, None)
        if self._active_run_id == run_id:
            self._active_run_id = None
        lb = int(logical_bytes)
        bb = int(block_bytes)
        self.data["logical_bytes_cumulative"] += lb
        if logical_estimated:
            self.data["logical_bytes_estimated_cumulative"] += lb
        else:
            self.data["logical_bytes_measured_cumulative"] += lb
        self.data["block_bytes_cumulative"] += bb
        self.data["completed_runs"][run_id] = {
            "utc": utc_now(),
            "logical_bytes": lb,
            "logical_kind": "estimated_or_reconstructed" if logical_estimated else "measured",
            "block_bytes": bb,
            "record_file": str(record_file),
        }
        self.save()
        if self.data["block_bytes_cumulative"] >= self.block_abort:
            msg = (f"block-layer hard abort limit exceeded after {run_id}: "
                   f"{self.data['block_bytes_cumulative']} >= {self.block_abort}")
            self.data["aborted"] = True
            self.data["abort_reason"] = msg
            self.save()
            raise BudgetAbort(msg)

    def record_failed_run(self, run_id, status, logical_bytes_est=0, block_bytes=None,
                          block_unknown=False, error=None):
        """Persist consumption from a failed, timed-out, or interrupted run WITHOUT
        classifying it as completed. Unknown block consumption is explicitly flagged
        rather than silently treated as zero."""
        pending = self.data["pending_runs"].pop(run_id, {})
        if self._active_run_id == run_id:
            self._active_run_id = None
        est_lb = int(logical_bytes_est if logical_bytes_est is not None else pending.get("projected_logical_bytes", 0))
        self.data["logical_bytes_cumulative"] += est_lb
        self.data["logical_bytes_estimated_cumulative"] += est_lb
        entry = {
            "run_id": run_id,
            "utc": utc_now(),
            "status": status,
            "logical_bytes_estimated": est_lb,
            "block_bytes": None if block_unknown else int(block_bytes or 0),
            "block_unknown": bool(block_unknown),
            "error": str(error) if error is not None else None,
        }
        self.data["failed_runs"].append(entry)
        if block_unknown:
            self.data["unknown_block_runs"].append(run_id)
            self.data["aborted"] = True
            self.data["abort_reason"] = (
                f"unknown block consumption in {run_id}; explicit reconciliation required"
            )
        elif block_bytes is not None:
            self.data["block_bytes_cumulative"] += int(block_bytes)
        self.save()
        if not block_unknown and self.data["block_bytes_cumulative"] >= self.block_abort:
            msg = (f"block-layer hard abort limit exceeded after failed {run_id}: "
                   f"{self.data['block_bytes_cumulative']} >= {self.block_abort}")
            self.data["aborted"] = True
            self.data["abort_reason"] = msg
            self.save()
            raise BudgetAbort(msg)


def write_jsonl(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\n")


def run_recover(wal_dir):
    cmd = [str(BIN / "bb_recover"), "--dir", str(wal_dir), "--json"]
    r = sp.run(cmd, text=True, capture_output=True, timeout=120)
    if r.returncode not in (0, 2):
        raise RuntimeError(f"bb_recover failed rc={r.returncode}: {r.stderr}")
    return json.loads(r.stdout), r.returncode


def _finalize_failed_block_bytes(sec_before, stat_path, smoke):
    if smoke:
        return 0, False
    try:
        run_sync()
        sec_after = read_sectors_written(stat_path)
        return compute_block_delta_bytes(sec_before, sec_after), False
    except (OSError, sp.SubprocessError, GuardError):
        return None, True


def run_single_pair(run_id, out_dir, data_dir, shm_name, state, stat_path,
                    writer_role, cli_mode, sync_ms, batch, rate, duration_s,
                    prod_cpu=0, writer_cpu=1, seg_bytes=None, max_segments=0,
                    smoke=False, meta=None, projected_logical_bytes=0):
    run_dir = Path(tempfile.mkdtemp(prefix=f"{run_id}-", dir=data_dir))
    ring_path = RAM / shm_name.lstrip("/")
    if not smoke:
        run_sync()
    sec_before = read_sectors_written(stat_path) if not smoke else 0
    if state is not None and not smoke:
        state.reserve_run(run_id, projected_logical_bytes, sec_before=sec_before)
    temp_before = read_temp_c()
    gov_before = read_text_opt(DEFAULT_GOV_PATH)
    throt_before = read_throttled()

    w_cmd = [str(BIN / f"bb_{writer_role}"), "--dir", str(run_dir), "--name", shm_name,
             "--batch", str(batch), "--exit-on-idle", "0", "--wait-ring", "10000"]
    if writer_role == "writer":
        w_cmd += ["--mode", cli_mode, "--sync-ms", str(sync_ms), "--max-segments", str(max_segments),
                  "--cpu", str(writer_cpu)]
    if seg_bytes is not None:
        w_cmd += ["--seg-bytes", str(seg_bytes)]
    p_cmd = [str(BIN / "bb_producer"), "--name", shm_name, "--rate", str(rate),
             "--duration", str(duration_s), "--cpu", str(prod_cpu)]

    t0 = time.monotonic()
    w_proc = p_proc = None
    try:
        w_proc = sp.Popen(w_cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        time.sleep(0.05)
        p_proc = sp.Popen(p_cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        timeout = max(30, int(duration_s * 3 + 30))
        p_out, p_err = p_proc.communicate(timeout=timeout)
        w_out, w_err = w_proc.communicate(timeout=timeout)
        elapsed = time.monotonic() - t0
        if p_proc.returncode != 0:
            raise RuntimeError(f"producer failed in {run_id} rc={p_proc.returncode}: {p_err}")
        if w_proc.returncode != 0:
            raise RuntimeError(f"writer failed in {run_id} rc={w_proc.returncode}: {w_err}")
        p_json = json.loads(p_out.strip().splitlines()[-1])
        w_json = json.loads(w_out.strip().splitlines()[-1])
        if not smoke:
            run_sync()
        sec_after = read_sectors_written(stat_path) if not smoke else 0
        block_bytes = compute_block_delta_bytes(sec_before, sec_after) if not smoke else 0
        logical_bytes = int(w_json.get("bytes_written", 0))
    except BaseException as exc:
        for pr in (p_proc, w_proc):
            if pr is not None and pr.poll() is None:
                pr.kill()
                try:
                    pr.wait(timeout=5)
                except sp.TimeoutExpired:
                    pass
        blk_b, blk_unk = _finalize_failed_block_bytes(sec_before, stat_path, smoke)
        status = "timeout" if isinstance(exc, sp.TimeoutExpired) else (
            "interrupted" if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else "failed"
        )
        if state is not None and not smoke:
            state.record_failed_run(
                run_id, status,
                logical_bytes_est=projected_logical_bytes,
                block_bytes=blk_b,
                block_unknown=blk_unk,
                error=repr(exc),
            )
        shutil.rmtree(run_dir, ignore_errors=True)
        try:
            ring_path.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, sp.TimeoutExpired):
            raise RuntimeError(f"timeout in {run_id}") from exc
        raise

    rec_json, rec_rc = (None, None)
    if writer_role == "writer":
        rec_json, rec_rc = run_recover(run_dir)

    # Remove segment files to keep disk usage tiny (record summary preserved)
    shutil.rmtree(run_dir, ignore_errors=True)
    try:
        ring_path.unlink(missing_ok=True)
    except OSError:
        pass

    record = {
        "run_id": run_id,
        "utc": utc_now(),
        "storage": "tmpfs" if smoke else "card_ext4",
        "meta": meta or {},
        "writer_cmd": w_cmd,
        "producer_cmd": p_cmd,
        "wall_elapsed_s": round(elapsed, 4),
        "rate_req_evps": rate,
        "duration_req_s": duration_s,
        "batch": batch,
        "sync_ms": sync_ms,
        "producer": p_json,
        "writer": w_json,
        "recover": rec_json,
        "recover_rc": rec_rc,
        "logical_bytes": logical_bytes,
        "block_bytes": block_bytes,
        "write_amp": round(block_bytes / logical_bytes, 4) if (logical_bytes > 0 and not smoke) else None,
        "temp_before_c": temp_before,
        "temp_after_c": read_temp_c(),
        "governor_before": gov_before,
        "governor_after": read_text_opt(DEFAULT_GOV_PATH),
        "throttled_before": throt_before,
        "throttled_after": read_throttled(),
    }
    return record


def run_e1(args, state, meta):
    out_file = args.out_dir / "e1.jsonl"
    for mode_id, role, cli_mode, sync_ms, batch, rate, dur, reps, est_pad_mb in E1_MATRIX:
        if args.smoke:
            dur, reps = 0.5, 1
        for rep in range(reps):
            run_id = f"E1-{mode_id}-r{rep}"
            if state.is_done(run_id):
                print(f"[SKIP resume] {run_id}", flush=True)
                continue
            proj = int(rate * dur * RECORD_BYTES + (est_pad_mb * 1_000_000 / max(1, reps)))
            if not args.smoke:
                state.check_projection(proj, run_id)
            rec = run_single_pair(
                run_id, args.out_dir, args.data_dir, f"/bb_e1_{uuid.uuid4().hex[:8]}",
                state, args.stat_path, role, cli_mode, sync_ms, batch, rate, dur,
                smoke=args.smoke, meta=meta, projected_logical_bytes=proj,
            )
            rec["experiment"] = "E1"
            rec["mode_id"] = mode_id
            rec["rep"] = rep
            write_jsonl(out_file, rec)
            state.record_run(run_id, rec["logical_bytes"], rec["block_bytes"], out_file)
            print(f"[DONE] {run_id} committed={rec['writer']['committed']} "
                  f"evps={rec['writer']['committed_evps']} blk={rec['block_bytes']} B", flush=True)


def run_e1b(args, state, meta):
    out_file = args.out_dir / "e1b.jsonl"
    for mode_id, cli_mode, sync_ms, batch, rates, step_s, est_pad_mb in E1B_MATRIX:
        if args.smoke:
            step_s = 0.3
            rates = [rates[0]]
        for rate in rates:
            run_id = f"E1b-{mode_id}-{rate}"
            if state.is_done(run_id):
                print(f"[SKIP resume] {run_id}", flush=True)
                continue
            proj = int(rate * step_s * RECORD_BYTES + (est_pad_mb * 1_000_000 / max(1, len(rates))))
            if not args.smoke:
                state.check_projection(proj, run_id)
            rec = run_single_pair(
                run_id, args.out_dir, args.data_dir, f"/bb_e1b_{uuid.uuid4().hex[:8]}",
                state, args.stat_path, "writer", cli_mode, sync_ms, batch, rate, step_s,
                smoke=args.smoke, meta=meta, projected_logical_bytes=proj,
            )
            rec["experiment"] = "E1b"
            rec["mode_id"] = mode_id
            write_jsonl(out_file, rec)
            state.record_run(run_id, rec["logical_bytes"], rec["block_bytes"], out_file)
            print(f"[DONE] {run_id} committed={rec['writer']['committed']} "
                  f"drops={rec['producer']['dropped']} evps={rec['writer']['committed_evps']}", flush=True)


def run_e2(args, state, meta):
    run_id = "E2-crc32c"
    out_file = args.out_dir / "e2.jsonl"
    if state.is_done(run_id):
        print(f"[SKIP resume] {run_id}", flush=True)
        return
    records = 1_000_000 if args.smoke else 10_000_000
    cmd = [str(BIN / "bench_crc32c"), "--records", str(records), "--cpu", "0"]
    r = sp.run(cmd, text=True, capture_output=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"bench_crc32c failed rc={r.returncode}: {r.stderr}")
    data = json.loads(r.stdout.strip().splitlines()[-1])
    rec = {
        "run_id": run_id,
        "experiment": "E2",
        "utc": utc_now(),
        "storage": "ram_only",
        "meta": meta,
        "cmd": cmd,
        "result": data,
        "temp_after_c": read_temp_c(),
        "governor_after": read_text_opt(DEFAULT_GOV_PATH),
    }
    write_jsonl(out_file, rec)
    state.record_run(run_id, 0, 0, out_file)
    print(f"[DONE] {run_id} sw={data['sw_mbps']} MB/s hw={data['hw_mbps']} MB/s "
          f"speedup={data['speedup']}x parity={data['parity_ok']}", flush=True)


def reconstruct_e3_logical_bytes(case, trials):
    """Best-effort lower-bound logical bytes written from preserved E3 trial summaries.
    Distinguishes reconstructed bytes from projected budgets (excludes any pre-repair torn tail)."""
    if case in ("F2", "F3", "F3b"):
        return 0
    if case == "F1":
        rec_b = sum(t.get("valid", 0) * RECORD_BYTES for t in trials)
        pad_b = sum(t.get("pad", 0) * RECORD_BYTES for t in trials)
        hdr_b = sum(2 * RECORD_BYTES for t in trials if t.get("mode") != "naive")
        return rec_b + pad_b + hdr_b
    if case == "F4":
        return sum(20 * 1_048_576 for _ in trials)
    if case == "F5":
        return sum(t.get("valid", 0) * RECORD_BYTES + RECORD_BYTES for t in trials)
    return 0


def run_e3(args, state, meta):
    out_file = args.out_dir / "e3.jsonl"
    for case, planned_n, proj_bytes in E3_CASES:
        run_id = f"E3-{case}"
        if state.is_done(run_id):
            print(f"[SKIP resume] {run_id}", flush=True)
            continue
        is_card = case in ("F1", "F4", "F5")
        if not args.smoke and is_card:
            state.check_projection(proj_bytes, run_id)
            run_sync()
        sec_before = read_sectors_written(args.stat_path) if (not args.smoke and is_card) else 0
        if not args.smoke and is_card:
            state.reserve_run(run_id, proj_bytes, sec_before=sec_before)
        cmd = [sys.executable, str(ROOT / "chaos" / "fault_inject.py"), "--case", case, "--seed", str(args.seed)]
        if not args.smoke:
            cmd.append("--full")
        if is_card and not args.smoke:
            cmd += ["--data-dir", str(args.data_dir)]
        t0 = time.monotonic()
        try:
            r = sp.run(cmd, text=True, capture_output=True, timeout=1800)
            elapsed = time.monotonic() - t0
            if not args.smoke and is_card:
                run_sync()
            sec_after = read_sectors_written(args.stat_path) if (not args.smoke and is_card) else 0
            block_bytes = compute_block_delta_bytes(sec_before, sec_after) if (not args.smoke and is_card) else 0
            trials = []
            evidence_dir = None
            for line in r.stdout.splitlines():
                if line.startswith("Evidence: "):
                    evidence_dir = line.split("Evidence: ", 1)[1].strip()
                elif line.startswith('{"case": '):
                    trials.append(json.loads(line))
            if r.returncode != 0:
                raise RuntimeError(f"E3 {case} failed rc={r.returncode}: {r.stderr[-800:]}")
        except BaseException as exc:
            if not args.smoke and is_card:
                blk_b, blk_unk = _finalize_failed_block_bytes(sec_before, args.stat_path, smoke=False)
                status = "timeout" if isinstance(exc, sp.TimeoutExpired) else (
                    "interrupted" if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else "failed"
                )
                state.record_failed_run(
                    run_id, status,
                    logical_bytes_est=proj_bytes,
                    block_bytes=blk_b,
                    block_unknown=blk_unk,
                    error=repr(exc),
                )
            raise
        logical_recon = reconstruct_e3_logical_bytes(case, trials) if (is_card and not args.smoke) else 0
        rec = {
            "run_id": run_id,
            "experiment": "E3",
            "case": case,
            "utc": utc_now(),
            "storage": "card_ext4" if (is_card and not args.smoke) else "tmpfs",
            "meta": meta,
            "cmd": cmd,
            "rc": r.returncode,
            "wall_elapsed_s": round(elapsed, 3),
            "planned_trials": planned_n if not args.smoke else len(trials),
            "executed_trials": len(trials),
            "trials": trials,
            "evidence_dir": evidence_dir,
            "logical_bytes_projected": proj_bytes if (is_card and not args.smoke) else 0,
            "logical_bytes_reconstructed": logical_recon,
            "block_bytes": block_bytes,
        }
        write_jsonl(out_file, rec)
        state.record_run(run_id, logical_recon, block_bytes, out_file, logical_estimated=True)
        print(f"[DONE] {run_id} trials={len(trials)} elapsed={elapsed:.1f}s blk={block_bytes} B", flush=True)


def run_e4(args, state, meta):
    dur = 3 if args.smoke else E4_CONFIG["duration_s"]
    run_id = f"E4-soak-{dur}s"
    out_file = args.out_dir / "e4.jsonl"
    if state.is_done(run_id):
        print(f"[SKIP resume] {run_id}", flush=True)
        return
    rate = E4_CONFIG["rate_evps"]
    proj = int(rate * dur * RECORD_BYTES)
    if not args.smoke:
        state.check_projection(proj, run_id)

    run_dir = Path(tempfile.mkdtemp(prefix="E4-", dir=args.data_dir))
    shm_name = f"/bb_e4_{uuid.uuid4().hex[:8]}"
    ring_path = RAM / shm_name.lstrip("/")

    if not args.smoke:
        run_sync()
    sec_start = read_sectors_written(args.stat_path) if not args.smoke else 0
    if not args.smoke:
        state.reserve_run(run_id, proj, sec_before=sec_start)
    gov_start = read_text_opt(DEFAULT_GOV_PATH)
    throt_start = read_throttled()
    temp_start = read_temp_c()

    w_cmd = [str(BIN / "bb_writer"), "--dir", str(run_dir), "--name", shm_name,
             "--mode", E4_CONFIG["mode"], "--sync-ms", str(E4_CONFIG["sync_ms"]),
             "--batch", str(E4_CONFIG["batch"]), "--cpu", str(E4_CONFIG["writer_cpu"]),
             "--exit-on-idle", "0", "--wait-ring", "10000"]
    p_cmd = [str(BIN / "bb_producer"), "--name", shm_name, "--rate", str(rate),
             "--duration", str(dur), "--cpu", str(E4_CONFIG["prod_cpu"])]
    s_cmd = ["stress-ng", "--cpu", "2", "--taskset", E4_CONFIG["stress_cpus"],
             "--timeout", f"{dur + 15}s", "--quiet"]

    samples = []
    t0 = time.monotonic()
    s_proc = w_proc = p_proc = None
    try:
        s_proc = sp.Popen(s_cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True) if shutil.which("stress-ng") else None
        w_proc = sp.Popen(w_cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        time.sleep(0.05)
        p_proc = sp.Popen(p_cmd, stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        while p_proc.poll() is None:
            time.sleep(5.0 if not args.smoke else 0.5)
            cur_sec = read_sectors_written(args.stat_path) if not args.smoke else 0
            cur_blk = compute_block_delta_bytes(sec_start, cur_sec) if not args.smoke else 0
            if not args.smoke:
                state.check_block_limit(cur_blk, label="E4-periodic", active_run_id=run_id)
            samples.append({
                "t_s": round(time.monotonic() - t0, 2),
                "temp_c": read_temp_c(),
                "throttled": read_throttled(),
                "governor": read_text_opt(DEFAULT_GOV_PATH),
                "block_bytes_so_far": cur_blk,
                "ring": read_ring_counters(ring_path),
            })
        p_out, p_err = p_proc.communicate(timeout=30)
        w_out, w_err = w_proc.communicate(timeout=60)
        if p_proc.returncode != 0:
            raise RuntimeError(f"E4 producer failed rc={p_proc.returncode}: {p_err}")
        if w_proc.returncode != 0:
            raise RuntimeError(f"E4 writer failed rc={w_proc.returncode}: {w_err}")
    except BaseException as exc:
        for pr in (p_proc, w_proc):
            if pr is not None and pr.poll() is None:
                pr.kill()
                try:
                    pr.wait(timeout=5)
                except sp.TimeoutExpired:
                    pass
        if not args.smoke and not isinstance(exc, BudgetAbort):
            blk_b, blk_unk = _finalize_failed_block_bytes(sec_start, args.stat_path, smoke=False)
            status = "timeout" if isinstance(exc, sp.TimeoutExpired) else (
                "interrupted" if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else "failed"
            )
            state.record_failed_run(
                run_id, status,
                logical_bytes_est=proj,
                block_bytes=blk_b,
                block_unknown=blk_unk,
                error=repr(exc),
            )
        raise
    finally:
        if s_proc is not None and s_proc.poll() is None:
            s_proc.terminate()
            try:
                s_proc.communicate(timeout=10)
            except sp.TimeoutExpired:
                s_proc.kill()

    p_json = json.loads(p_out.strip().splitlines()[-1])
    w_json = json.loads(w_out.strip().splitlines()[-1])
    if not args.smoke:
        run_sync()
    sec_end = read_sectors_written(args.stat_path) if not args.smoke else 0
    block_bytes = compute_block_delta_bytes(sec_start, sec_end) if not args.smoke else 0
    logical_bytes = int(w_json.get("bytes_written", 0))
    rec_json, rec_rc = run_recover(run_dir)
    shutil.rmtree(run_dir, ignore_errors=True)
    try:
        ring_path.unlink(missing_ok=True)
    except OSError:
        pass

    temps = [s["temp_c"] for s in samples if s["temp_c"] is not None]
    temp_end = read_temp_c()
    if temp_end is not None:
        temps.append(temp_end)

    rec = {
        "run_id": run_id,
        "experiment": "E4",
        "duration_req_s": dur,
        "utc": utc_now(),
        "storage": "tmpfs" if args.smoke else "card_ext4",
        "meta": meta,
        "writer_cmd": w_cmd,
        "producer_cmd": p_cmd,
        "stress_cmd": s_cmd if s_proc is not None else None,
        "producer": p_json,
        "writer": w_json,
        "recover": rec_json,
        "recover_rc": rec_rc,
        "logical_bytes": logical_bytes,
        "block_bytes": block_bytes,
        "write_amp": round(block_bytes / logical_bytes, 4) if (logical_bytes > 0 and not args.smoke) else None,
        "governor_start": gov_start,
        "governor_end": read_text_opt(DEFAULT_GOV_PATH),
        "throttled_start": throt_start,
        "throttled_end": read_throttled(),
        "temp_start_c": temp_start,
        "temp_peak_c": max(temps) if temps else None,
        "temp_end_c": temp_end,
        "samples": samples,
    }
    write_jsonl(out_file, rec)
    state.record_run(run_id, logical_bytes, block_bytes, out_file)
    print(f"[DONE] {run_id} committed={w_json['committed']} drops={p_json['dropped']} "
          f"temp_peak={rec['temp_peak_c']}C blk={block_bytes} B", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", choices=["E1", "E1b", "E2", "E3", "E4", "all"], default="all")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "bb_bench_data")
    parser.add_argument("--out-dir", type=Path, default=Path("/tmp/bb_benchmark_results"))
    parser.add_argument("--stat-path", type=Path, default=DEFAULT_BLOCK_STAT)
    parser.add_argument("--expected-device", default="mmcblk0")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="reduced RAM-backed smoke test (0 B card writes)")
    parser.add_argument("--resume", action="store_true", help="skip completed runs recorded in state.json")
    args = parser.parse_args()

    budget = projected_budget()
    if args.dry_run:
        print(json.dumps({"mode": "dry_run", "seed": args.seed, "budget": budget}, indent=2))
        if budget["total_projected_bytes"] > LOGICAL_CAP_BYTES:
            raise BudgetAbort("projected budget exceeds 2.00 GB logical cap")
        return

    if args.smoke:
        args.data_dir = Path(tempfile.mkdtemp(prefix="bb_p5_smoke_data_", dir=RAM))
        args.out_dir = Path(tempfile.mkdtemp(prefix="bb_p5_smoke_out_", dir=RAM))
        fs_info = verify_card_filesystem(args.data_dir, allow_tmpfs=True)
    else:
        needs_card = args.experiment in ("E1", "E1b", "E3", "E4", "all")
        fs_info = verify_card_filesystem(args.data_dir, expected_device=args.expected_device,
                                         allow_tmpfs=not needs_card)
        args.out_dir.mkdir(parents=True, exist_ok=True)
        # Check disk space >= 2.5 GB free on card
        free_b = shutil.disk_usage(args.data_dir).free
        if needs_card and free_b < 2_500_000_000:
            raise GuardError(f"insufficient disk space on {args.data_dir}: {free_b} B")

    state_path = args.out_dir / "state.json"
    if state_path.is_file() and not args.resume and not args.smoke:
        raise GuardError(f"{state_path} already exists; pass --resume to continue or use a new --out-dir")
    state = CampaignState(state_path, stat_path=args.stat_path)
    meta = {**env_metadata(), "fs": fs_info, "seed": args.seed}

    order = ["E2", "E1", "E1b", "E3", "E4"] if args.experiment == "all" else [args.experiment]
    try:
        for exp in order:
            if exp == "E1":
                run_e1(args, state, meta)
            elif exp == "E1b":
                run_e1b(args, state, meta)
            elif exp == "E2":
                run_e2(args, state, meta)
            elif exp == "E3":
                run_e3(args, state, meta)
            elif exp == "E4":
                run_e4(args, state, meta)
    finally:
        if args.smoke:
            shutil.rmtree(args.data_dir, ignore_errors=True)
            shutil.rmtree(args.out_dir, ignore_errors=True)

    print(f"COMPLETE: logical={state.data['logical_bytes_cumulative']} B, "
          f"block={state.data['block_bytes_cumulative']} B, runs={len(state.data['completed_runs'])}", flush=True)


if __name__ == "__main__":
    main()
