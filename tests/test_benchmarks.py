"""Unit tests for benchmark runner guards, accounting, and analyzer."""
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "chaos"))
sys.path.insert(0, str(ROOT / "analysis"))

import run_benchmarks as rb  # noqa: E402
import analyze_results as ar  # noqa: E402


def test_dry_run_budget_within_cap():
    b = rb.projected_budget()
    assert b["E2_bytes"] == 0
    assert b["total_projected_bytes"] <= rb.LOGICAL_CAP_BYTES
    assert b["logical_cap_bytes"] == 2_000_000_000
    assert b["block_hard_abort_bytes"] == 5_000_000_000


def test_read_sectors_written_valid(tmp_path):
    p = tmp_path / "stat"
    p.write_text("9086 10472 858907 12022 4921 6866 4418771 287530 0 59496 302039\n")
    assert rb.read_sectors_written(p) == 4418771
    assert rb.compute_block_delta_bytes(4418771, 4418773) == 1024


def test_read_sectors_written_missing_or_malformed(tmp_path):
    with pytest.raises(rb.GuardError, match="missing"):
        rb.read_sectors_written(tmp_path / "nope")
    bad = tmp_path / "bad"
    bad.write_text("1 2 3\n")
    with pytest.raises(rb.GuardError, match="malformed"):
        rb.read_sectors_written(bad)
    nonint = tmp_path / "nonint"
    nonint.write_text("1 2 3 4 5 6 abc 8 9 10 11\n")
    with pytest.raises(rb.GuardError, match="non-integer"):
        rb.read_sectors_written(nonint)


def test_counter_rollback_rejected():
    with pytest.raises(rb.GuardError, match="rollback"):
        rb.compute_block_delta_bytes(100, 99)


def test_logical_cap_projection_abort(tmp_path):
    st = rb.CampaignState(tmp_path / "state.json", logical_cap=1000, block_abort=5000)
    st.check_projection(600, "ok-run")
    st.record_run("r1", 600, 600, "f1")
    with pytest.raises(rb.BudgetAbort, match="logical cap"):
        st.check_projection(500, "too-big")
    # Persisted abort state survives reload
    st2 = rb.CampaignState(tmp_path / "state.json", logical_cap=1000, block_abort=5000)
    assert st2.data["aborted"] is True
    assert st2.is_done("r1") is True


def test_block_hard_abort_guard(tmp_path):
    st = rb.CampaignState(tmp_path / "state.json", logical_cap=10_000, block_abort=2048)
    with pytest.raises(rb.BudgetAbort, match="hard abort"):
        st.check_block_limit(2048, label="mocked")
    assert st.data["aborted"] is True


def test_tmpfs_refused_for_card_experiment(tmp_path):
    # On Linux CI/Pi /dev/shm is tmpfs; skip cleanly if not tmpfs (e.g. non-Linux)
    shm = Path("/dev/shm")
    if not shm.is_dir():
        pytest.skip("no /dev/shm")
    with pytest.raises(rb.GuardError, match="tmpfs"):
        rb.verify_card_filesystem(shm, allow_tmpfs=False)


def test_analyze_f6_log_parser(tmp_path):
    log = tmp_path / "f6.log"
    sample = {
        "case": "F6", "mode": "batch100", "oracle": 1000, "unique": 1000,
        "lost_pre_drop": 0, "post_drop_ack": 1500, "duplicates": 0, "bad_records": 0,
    }
    log.write_text("prefix\t" + json.dumps(sample) + "\n")
    parsed = ar.parse_f6_ci_log(log)
    assert len(parsed) == 1
    assert parsed[0]["oracle"] == 1000
    assert parsed[0]["lost_pre_drop"] == 0


def test_reconstruct_e3_logical_bytes():
    f1 = [
        {"mode": "odirect", "valid": 100, "pad": 10},
        {"mode": "naive", "valid": 100, "pad": 0},
    ]
    # odirect: (100+10)*64 + 2*64 hdr; naive: 100*64 + 0 hdr
    assert rb.reconstruct_e3_logical_bytes("F1", f1) == (110 * 64 + 128 + 100 * 64)
    assert ar.reconstruct_e3_logical("F1", f1) == rb.reconstruct_e3_logical_bytes("F1", f1)
    assert rb.reconstruct_e3_logical_bytes("F4", [{}, {}]) == 2 * 20 * 1_048_576
    assert rb.reconstruct_e3_logical_bytes("F5", [{"valid": 65536}]) == 65536 * 64 + 64
    assert rb.reconstruct_e3_logical_bytes("F2", [{"valid": 1000}]) == 0


def test_analyze_timeout_latency_semantics_and_accounting(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "state.json").write_text(json.dumps({
        "completed_runs": {
            "E1b-fsync-batch1-5000": {"status": "skipped_budget_protection"},
            "E1b-fsync-batch1-10000": {"status": "skipped_budget_protection"},
            "E1b-fsync-batch1-20000": {"status": "skipped_budget_protection"},
        }
    }))
    (raw / "e1.jsonl").write_text("\n".join([
        json.dumps({
            "mode_id": "none", "logical_bytes": 1000, "block_bytes": 1024, "write_amp": 1.024,
            "producer": {"offered": 100, "enqueued": 100, "dropped": 0, "elapsed_s": 1.0},
            "writer": {"committed": 100, "committed_evps": 100.0, "pad_records": 0,
                       "commit_p50_ns": 1000, "commit_p99_ns": 2000, "commit_p999_ns": 3000,
                       "commit_overflow": 0, "write_ret_p50_ns": 1000, "write_ret_p99_ns": 2000,
                       "seal_max_ns": 5000},
        }),
        json.dumps({
            "mode_id": "naive", "logical_bytes": 1000, "block_bytes": 1000, "write_amp": 1.0,
            "producer": {"offered": 100, "enqueued": 100, "dropped": 0, "elapsed_s": 1.0},
            "writer": {"committed": 100, "committed_evps": 100.0,
                       "fflush_p50_ns": 500, "fflush_p99_ns": 900, "fflush_p999_ns": 1200,
                       "fflush_overflow": 0},
        }),
        json.dumps({
            "mode_id": "fsync-batch1", "status": "timeout_60s_saturated",
            "logical_bytes": 1200000, "block_bytes": 306475008, "write_amp": 255.4,
        }),
    ]) + "\n")
    rows = ar.build_rows(raw)
    by_mode = {(r["experiment"], r["mode"]): r for r in rows}
    assert by_mode[("E1", "none")]["latency_kind"] == "write_return_only"
    assert by_mode[("E1", "none")]["commit_p50_ms_med"] == ""
    assert by_mode[("E1", "none")]["commit_p99_ms_med"] == ""
    assert by_mode[("E1", "none")]["commit_p999_ms_med"] == ""
    assert by_mode[("E1", "none")]["write_ret_p50_ms_med"] != ""
    assert by_mode[("E1", "naive")]["latency_kind"] == "flush_return_only"
    assert by_mode[("E1", "naive")]["commit_p50_ms_med"] == ""
    assert by_mode[("E1", "naive")]["commit_p99_ms_med"] == ""
    assert by_mode[("E1", "naive")]["commit_p999_ms_med"] == ""
    assert by_mode[("E1", "naive")]["fflush_p50_ms_med"] != ""
    b1 = by_mode[("E1", "fsync-batch1")]
    assert b1["status"] == "timeout_60s_saturated"
    assert b1["logical_bytes_measured"] == 0
    assert b1["logical_bytes_estimated"] == 1200000
    assert by_mode[("E1b", "fsync-batch1@5000")]["status"] == "skipped_budget_protection"


def test_failed_run_accounting_and_unknown_block_counter(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=5000, block_abort=10_000)
    st.reserve_run("E1-bad", projected_logical_bytes=1200, sec_before=100)
    st.record_failed_run("E1-bad", "timeout", logical_bytes_est=1200, block_bytes=2048,
                         block_unknown=False, error="TimeoutExpired")
    # Reload across resume: failed run must NOT be completed and budget must NOT be reclaimed
    st2 = rb.CampaignState(sp_path, logical_cap=5000, block_abort=10_000)
    assert not st2.is_done("E1-bad")
    assert st2.data["pending_runs"] == {}
    assert st2.data["logical_bytes_cumulative"] == 1200
    assert st2.data["logical_bytes_estimated_cumulative"] == 1200
    assert st2.data["logical_bytes_measured_cumulative"] == 0
    assert st2.data["block_bytes_cumulative"] == 2048
    assert len(st2.data["failed_runs"]) == 1

    # Unknown block counter must NOT silently record 0
    st2.reserve_run("E3-bad", projected_logical_bytes=500, sec_before=104)
    st2.record_failed_run("E3-bad", "failed", logical_bytes_est=500, block_bytes=None,
                          block_unknown=True, error="GuardError")
    st3 = rb.CampaignState(sp_path, logical_cap=5000, block_abort=10_000)
    assert "E3-bad" in st3.data["unknown_block_runs"]
    assert st3.data["failed_runs"][-1]["block_bytes"] is None
    assert st3.data["failed_runs"][-1]["block_unknown"] is True
    assert st3.data["logical_bytes_cumulative"] == 1700


def test_run_single_pair_timeout_persists_failed_accounting(tmp_path, monkeypatch):
    import subprocess as sp
    stat = tmp_path / "stat"
    stat.write_text("0 0 0 0 0 0 100 0 0 0 0\n")
    st = rb.CampaignState(tmp_path / "state.json", stat_path=stat, logical_cap=500_000, block_abort=100_000)

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.returncode = None
            self.killed = False
        def communicate(self, timeout=None):
            stat.write_text("0 0 0 0 0 0 104 0 0 0 0\n")
            raise sp.TimeoutExpired(cmd="fake", timeout=timeout)
        def poll(self):
            return self.returncode
        def kill(self):
            self.killed = True
            self.returncode = -9
        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(rb, "run_sync", lambda: None)
    monkeypatch.setattr(rb, "read_throttled", lambda: "throttled=0x0")
    monkeypatch.setattr(rb.sp, "Popen", FakeProc)
    with pytest.raises(RuntimeError, match="timeout in E1-fake"):
        rb.run_single_pair(
            "E1-fake", tmp_path, tmp_path, "/bb_fake_ring", st, stat,
            "writer", "fsync-every", 10, 1, 5000, 1,
            smoke=False, projected_logical_bytes=320_000,
        )
    # Persisted before exception propagated
    reloaded = rb.CampaignState(tmp_path / "state.json", stat_path=stat)
    assert not reloaded.is_done("E1-fake")
    assert reloaded.data["logical_bytes_estimated_cumulative"] == 320_000
    assert reloaded.data["block_bytes_cumulative"] == 4 * 512
    assert reloaded.data["failed_runs"][0]["status"] == "timeout"


def test_pending_reservation_survives_restart_and_blocks_cap(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=100, block_abort=10_000)
    st.reserve_run("E1-crash", projected_logical_bytes=80, sec_before=10)
    # Unexpected termination before record_run() or record_failed_run()
    reloaded = rb.CampaignState(sp_path, logical_cap=100, block_abort=10_000)
    assert "E1-crash" in reloaded.data["pending_runs"]
    assert reloaded.reserved_logical_bytes() == 80
    with pytest.raises(rb.BudgetAbort, match="pending"):
        reloaded.check_projection(30, "next")
    assert reloaded.data["aborted"] is True
    # Reservation is NOT silently discarded after abort
    reloaded2 = rb.CampaignState(sp_path, logical_cap=100, block_abort=10_000)
    assert "E1-crash" in reloaded2.data["pending_runs"]


def test_pending_reservation_even_within_cap_fails_closed_after_restart(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=1000, block_abort=10_000)
    st.reserve_run("E1-interrupted", projected_logical_bytes=80, sec_before=10)
    reloaded = rb.CampaignState(sp_path, logical_cap=1000, block_abort=10_000)
    with pytest.raises(rb.BudgetAbort, match="explicit reconciliation required"):
        reloaded.check_projection(10, "next")
    assert reloaded.data["aborted"] is True


def test_unknown_block_consumption_blocks_current_and_restarted_campaigns(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=10_000, block_abort=10_000)
    st.reserve_run("E3-unk", projected_logical_bytes=500, sec_before=50)
    st.record_failed_run("E3-unk", "failed", logical_bytes_est=500, block_bytes=None,
                         block_unknown=True, error="GuardError")
    # Current campaign blocked immediately
    with pytest.raises(rb.BudgetAbort, match="unknown block"):
        st.check_projection(10, "after-unk")
    # Reloaded campaign remains blocked
    reloaded = rb.CampaignState(sp_path, logical_cap=10_000, block_abort=10_000)
    assert reloaded.data["aborted"] is True
    assert "E3-unk" in reloaded.data["unknown_block_runs"]
    with pytest.raises(rb.BudgetAbort):
        reloaded.check_projection(10, "after-restart")
    with pytest.raises(rb.BudgetAbort):
        reloaded.check_block_limit(0, label="after-restart")


def test_reconcile_pending_no_double_counting_and_compat(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=1000, block_abort=10_000)
    st.reserve_run("E1-r0", projected_logical_bytes=200, sec_before=10)
    st.reconcile_pending("E1-r0", logical_bytes=150, block_bytes=512, as_completed=False)
    assert st.data["pending_runs"] == {}
    assert st.data["logical_bytes_cumulative"] == 150
    assert st.data["block_bytes_cumulative"] == 512
    # Second reconciliation attempt must fail (prevents double-counting)
    with pytest.raises(ValueError, match="not in pending_runs"):
        st.reconcile_pending("E1-r0", logical_bytes=150, block_bytes=512)
    # Legacy state.json compatibility (no pending_runs / failed_runs / unknown_block_runs keys)
    legacy = tmp_path / "legacy_state.json"
    legacy.write_text(json.dumps({
        "logical_bytes_cumulative": 100,
        "block_bytes_cumulative": 512,
        "completed_runs": {"old": {"logical_bytes": 100, "block_bytes": 512}},
        "aborted": False,
        "abort_reason": None,
    }))
    lst = rb.CampaignState(legacy, logical_cap=1000, block_abort=10_000)
    assert lst.is_done("old")
    lst.check_projection(100, "ok-legacy")


def test_duplicate_reservation_and_corrupt_state_rejected(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=1000, block_abort=10_000)
    st.reserve_run("E1-dup", projected_logical_bytes=100, sec_before=10)
    with pytest.raises(rb.BudgetAbort, match="duplicate"):
        st.reserve_run("E1-dup", projected_logical_bytes=100, sec_before=10)
    st.record_run("E1-dup", 100, 512, "f")
    with pytest.raises(rb.BudgetAbort, match="completed"):
        st.reserve_run("E1-dup", projected_logical_bytes=100, sec_before=12)

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json")
    with pytest.raises(rb.GuardError, match="corrupt"):
        rb.CampaignState(corrupt)
    neg = tmp_path / "neg.json"
    neg.write_text(json.dumps({"logical_bytes_cumulative": -1, "block_bytes_cumulative": 0,
                               "completed_runs": {}, "aborted": False}))
    with pytest.raises(rb.GuardError, match="invalid campaign counter"):
        rb.CampaignState(neg)


def test_rejected_workload_never_launches_subprocess(tmp_path, monkeypatch):
    stat = tmp_path / "stat"
    stat.write_text("0 0 0 0 0 0 100 0 0 0 0\n")
    st = rb.CampaignState(tmp_path / "state.json", stat_path=stat, logical_cap=100, block_abort=10_000)
    st.reserve_run("E1-open", projected_logical_bytes=80, sec_before=100)
    launched = []
    monkeypatch.setattr(rb, "run_sync", lambda: None)
    monkeypatch.setattr(rb.sp, "Popen", lambda *a, **kw: launched.append(a))
    with pytest.raises(rb.BudgetAbort):
        rb.run_single_pair(
            "E1-next", tmp_path, tmp_path, "/bb_no_launch", st, stat,
            "writer", "fdatasync-batch", 100, 64, 50_000, 1,
            smoke=False, projected_logical_bytes=30,
        )
    assert launched == [], "rejected workload must never launch card-backed subprocesses"


def test_active_e4_periodic_checks_and_restart_isolation(tmp_path):
    sp_path = tmp_path / "state.json"
    st = rb.CampaignState(sp_path, logical_cap=1_000_000_000, block_abort=10_000)
    st.reserve_run("E4-soak-600s", 384_000_000, sec_before=100)
    # Multiple periodic checks below threshold succeed and never double-count
    st.check_block_limit(512, label="E4-periodic", active_run_id="E4-soak-600s")
    st.check_block_limit(2048, label="E4-periodic", active_run_id="E4-soak-600s")
    assert st.data["block_bytes_cumulative"] == 0
    # A second experiment cannot start while E4 is pending
    with pytest.raises(rb.BudgetAbort, match="pending"):
        st.check_projection(100, "other-exp")
    # Restarting with unresolved E4 reservation MUST fail closed (process-local ownership lost)
    reloaded = rb.CampaignState(sp_path, logical_cap=1_000_000_000, block_abort=10_000)
    with pytest.raises(rb.BudgetAbort, match="pending"):
        reloaded.check_block_limit(512, label="E4-periodic", active_run_id="E4-soak-600s")
    # Reaching block threshold triggers abort on the active run
    st2 = rb.CampaignState(tmp_path / "state2.json", logical_cap=1_000_000_000, block_abort=4096)
    st2.reserve_run("E4-soak-600s", 384_000_000, sec_before=100)
    with pytest.raises(rb.BudgetAbort, match="hard abort"):
        st2.check_block_limit(4096, label="E4-periodic", active_run_id="E4-soak-600s")
    assert st2.data["aborted"] is True
    assert st2.data["block_bytes_cumulative"] == 4096
    # Successful finalization accounts consumption exactly once
    st3 = rb.CampaignState(tmp_path / "state3.json", logical_cap=1_000_000_000, block_abort=100_000)
    st3.reserve_run("E4-soak-600s", 384_000_000, sec_before=100)
    st3.check_block_limit(1024, label="E4-periodic", active_run_id="E4-soak-600s")
    st3.record_run("E4-soak-600s", 1000, 2048, "e4.jsonl")
    assert st3.data["pending_runs"] == {}
    assert st3.data["block_bytes_cumulative"] == 2048
    assert st3.data["logical_bytes_cumulative"] == 1000


def test_run_e4_smoke_false_mocked_periodic_monitoring(tmp_path, monkeypatch):
    import types
    stat = tmp_path / "stat"
    stat.write_text("0 0 0 0 0 0 100 0 0 0 0\n")
    st = rb.CampaignState(tmp_path / "state.json", stat_path=stat,
                          logical_cap=1_000_000_000, block_abort=1_000_000)
    out_dir = tmp_path / "out"
    data_dir = tmp_path / "data"
    out_dir.mkdir()
    data_dir.mkdir()

    class FakeProc:
        def __init__(self, cmd, *args, **kwargs):
            self.cmd = cmd
            self.polls = 0
            self.returncode = None
        def poll(self):
            self.polls += 1
            if "bb_producer" in self.cmd[0]:
                # Simulate 2 periodic checks incrementing block stat before completion
                if self.polls <= 2:
                    stat.write_text(f"0 0 0 0 0 0 {100 + self.polls * 10} 0 0 0 0\n")
                    return None
                self.returncode = 0
                return 0
            return self.returncode
        def communicate(self, timeout=None):
            if "bb_producer" in self.cmd[0]:
                return json.dumps({"offered": 100, "enqueued": 100, "dropped": 0, "elapsed_s": 1.0}) + "\n", ""
            if "bb_writer" in self.cmd[0]:
                self.returncode = 0
                return json.dumps({"committed": 100, "written": 100, "synchronized": 100,
                                   "bytes_written": 6464, "committed_evps": 100.0,
                                   "commit_p50_ns": 1000, "commit_p99_ns": 2000,
                                   "commit_p999_ns": 3000, "commit_overflow": 0}) + "\n", ""
            self.returncode = 0
            return "", ""
        def terminate(self):
            self.returncode = 0
        def kill(self):
            self.returncode = -9
        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(rb, "run_sync", lambda: None)
    monkeypatch.setattr(rb, "read_throttled", lambda: "throttled=0x0")
    monkeypatch.setattr(rb, "read_temp_c", lambda *a, **kw: 48.0)
    monkeypatch.setattr(rb, "read_text_opt", lambda *a, **kw: "ondemand")
    monkeypatch.setattr(rb, "run_recover", lambda *a, **kw: ({"valid_records": 100}, 0))
    monkeypatch.setattr(rb.time, "sleep", lambda *_: None)
    monkeypatch.setattr(rb.sp, "Popen", FakeProc)

    args = types.SimpleNamespace(smoke=False, data_dir=data_dir, out_dir=out_dir, stat_path=stat)
    rb.run_e4(args, st, {"meta": "synthetic"})
    assert st.is_done("E4-soak-600s")
    assert st.data["pending_runs"] == {}
    assert st.data["block_bytes_cumulative"] == 20 * 512
    assert st.data["logical_bytes_cumulative"] == 6464


# ---------- Histogram overflow & censoring regression tests ----------

def test_hist_overflow_zero():
    assert ar.quantile_overflowed(100_000, 0.50, count=1000, overflow_count=0) is False
    val, status = ar.classify_quantile_series([
        {"value_ns": 100_000, "q": 0.50, "count": 1000, "overflow_count": 0, "max_ns": 500_000},
        {"value_ns": 120_000, "q": 0.50, "count": 1000, "overflow_count": 0, "max_ns": 500_000},
    ])
    assert status == "in_range"
    assert abs(val - 0.11) < 1e-9


def test_hist_overflow_partial_p50_in_range_p99_censored():
    # 1000 samples, 20 overflows -> in_range = 980. p50 target=500 <= 980 (ok), p99 target=990 > 980 (overflow).
    assert ar.quantile_overflowed(50_000_000, 0.50, count=1000, overflow_count=20) is False
    assert ar.quantile_overflowed(4_500_000_000, 0.99, count=1000, overflow_count=20) is True


def test_hist_overflow_exact_boundary():
    lim = ar.HIST_RANGE_LIMIT_NS
    # Below limit and rank in-range -> not overflowed
    assert ar.quantile_overflowed(lim - 1, 0.99, count=1000, overflow_count=0) is False
    # At exact limit -> overflowed even if overflow_count omitted
    assert ar.quantile_overflowed(lim, 0.99, count=1000, overflow_count=None) is True


def test_hist_overflow_all_requested_censored():
    val, status = ar.classify_quantile_series([
        {"value_ns": 4_739_417_000, "q": 0.50, "count": 206107, "overflow_count": 121600, "max_ns": 4_739_417_000},
        {"value_ns": 4_699_388_000, "q": 0.50, "count": 205638, "overflow_count": 121904, "max_ns": 4_699_388_000},
        {"value_ns": 4_733_321_000, "q": 0.50, "count": 205018, "overflow_count": 121792, "max_ns": 4_733_321_000},
    ])
    assert val is None
    assert status == "overflow_censored"


def test_hist_max_equal_valid_percentile_not_overflow():
    # Equal to max_ns does NOT imply overflow when overflow_count == 0 and value < 2^32 ns
    assert ar.quantile_overflowed(381_195_000, 0.999, count=500000, overflow_count=0) is False


def test_hist_mixed_reps_exact_median_preserved():
    # Like E1 odirect-10ms p50: 2/3 in-range, 1/3 overflow -> true median is strictly determined by in-range values.
    val, status = ar.classify_quantile_series([
        {"value_ns": 4_160_750_000, "q": 0.50, "count": 221695, "overflow_count": 48803, "max_ns": 4_678_368_000},
        {"value_ns": 4_160_750_000, "q": 0.50, "count": 211263, "overflow_count": 56023, "max_ns": 4_625_685_000},
        {"value_ns": 4_382_256_000, "q": 0.50, "count": 216255, "overflow_count": 124032, "max_ns": 4_382_256_000},
    ])
    assert status == "mixed_1of3_overflow"
    assert abs(val - 4160.75) < 1e-6


def test_hist_mixed_reps_ambiguous_median_empty():
    # 1/3 in-range, 2/3 overflow -> median falls in censored tail -> must return None
    val, status = ar.classify_quantile_series([
        {"value_ns": 1_000_000_000, "q": 0.50, "count": 1000, "overflow_count": 0, "max_ns": 1_000_000_000},
        {"value_ns": 4_500_000_000, "q": 0.50, "count": 1000, "overflow_count": 600, "max_ns": 4_500_000_000},
        {"value_ns": 4_600_000_000, "q": 0.50, "count": 1000, "overflow_count": 600, "max_ns": 4_600_000_000},
    ])
    assert status == "mixed_2of3_overflow"
    assert val is None


def test_hist_missing_measurements_empty():
    val, status = ar.classify_quantile_series([
        {"value_ns": None, "q": 0.50, "count": 0, "overflow_count": 0, "max_ns": None},
    ])
    assert val is None
    assert status == ""


def test_hist_timeout_trial_row_has_no_fabricated_percentiles(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    (raw / "e1.jsonl").write_text(json.dumps({
        "mode_id": "fsync-batch1", "status": "timeout_60s_saturated",
        "logical_bytes": 1200000, "block_bytes": 306475008, "write_amp": 255.4,
    }) + "\n")
    rows = ar.build_rows(raw)
    assert len(rows) == 1
    assert rows[0]["status"] == "timeout_60s_saturated"
    assert rows[0]["latency_kind"] == "n/a"
    assert rows[0].get("commit_p50_ms_med", "") == ""


def test_public_plot_data_and_figures_from_tracked_json(tmp_path):
    import os
    import struct
    plot_data = ROOT / "results" / "plot_data.json"
    assert plot_data.is_file(), "tracked results/plot_data.json must exist for clean-checkout plotting"
    pdata = json.loads(plot_data.read_text(encoding="utf-8"))
    assert pdata["schema_version"] == 1
    assert pdata["hist_range_limit_ms"] > 4294.96
    # Verify expected experiment identities & histogram censoring metadata
    e1_modes = {r["mode_id"] for r in pdata["e1"]}
    assert {"none", "fdatasync-100ms", "fdatasync-10ms", "fsync-batch64", "odirect-10ms", "naive"} <= e1_modes
    assert any(r["mode_id"] == "fsync-batch64" and r["p99_overflow"] for r in pdata["e1"])
    assert any(r["mode_id"] == "odirect-10ms" and r["p99_overflow"] for r in pdata["e1"])
    assert {r["mode"] for r in pdata["f6"]} == {"none", "naive", "batch100", "odirect"}
    assert len(pdata["e1b"]) > 0
    assert pdata["e2"]["parity_ok"] is True
    assert len(pdata["e4_samples"]) > 0

    require_plot = os.environ.get("BB_REQUIRE_PLOTTING") == "1" or os.environ.get("CI") == "true"
    if require_plot:
        import matplotlib  # must fail loudly in CI rather than silently skip
    else:
        pytest.importorskip("matplotlib")

    import matplotlib.image as mpimg
    import plot_graphs as pg
    out = tmp_path / "figs"
    out.mkdir()
    pg.plot_e1(pdata["e1"], out, limit_ms=pdata["hist_range_limit_ms"])
    pg.plot_e1b(pdata["e1b"], out)
    pg.plot_e2(pdata["e2"], out)
    pg.plot_e3_e4(pdata["f6"], pdata["e4_samples"], out)
    for name in (
        "e1_throughput_latency.png",
        "e1b_rate_ramp.png",
        "e2_crc32c_speedup.png",
        "e3_e4_resilience_soak.png",
    ):
        p = out / name
        assert p.is_file(), f"missing rendered figure {name}"
        raw = p.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"{name} is not a valid PNG"
        assert raw[12:16] == b"IHDR", f"{name} missing PNG IHDR chunk"
        width, height = struct.unpack(">II", raw[16:24])
        assert width >= 800 and height >= 400, f"{name} unexpected dimensions {width}x{height}"
        arr = mpimg.imread(str(p))
        assert float(arr.std()) > 0.05, f"{name} appears blank (std={arr.std()})"


def test_partial_campaign_has_no_historical_claims(tmp_path):
    log = tmp_path / "f6.log"
    trial = {"case": "F6", "mode": "none", "oracle": 7, "lost_pre_drop": 2,
             "duplicates": 0, "bad_records": 0}
    log.write_text(json.dumps(trial) + "\n")
    (tmp_path / "e1.jsonl").write_text(json.dumps({"mode_id": "custom", "status": "failed"}))
    rows = ar.build_rows(tmp_path, log)
    assert len(rows) == 2
    assert "60s" not in rows[0]["notes"]
    assert rows[1]["trials"] == 1 and rows[1]["drops_total"] == 2
    assert "50705863922" not in rows[1]["notes"]
    data = ar.export_plot_data(tmp_path, log)
    assert not data["provenance"]
    assert not ar.is_v1_dataset(ar.export_plot_data(tmp_path, log, v1=True))
    assert ar.is_v1_dataset(json.loads((ROOT / "results/plot_data.json").read_text()))


def test_f6_plot_does_not_invent_zero_loss(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    import plot_graphs as pg
    figures = []
    monkeypatch.setattr(pg.plt, "close", lambda fig: figures.append(fig))
    pg.plot_e3_e4([], [], tmp_path)
    ax = figures[-1].axes[0]
    assert not ax.patches and any(t.get_text() == "No F6 data" for t in ax.texts)
    pg.plot_e3_e4([{"mode": "none", "lost_pre_drop_sum": 3, "trials": 1}], [], tmp_path)
    ax = figures[-1].axes[0]
    assert [bar.get_height() for bar in ax.patches] == [3]
    assert "n=1" in ax.get_xticklabels()[0].get_text()
    assert "76b5001" not in ax.get_title()


def test_archive_rejects_changed_csv_before_writing(tmp_path, monkeypatch):
    data = json.loads((ROOT / "results/plot_data.json").read_text())
    monkeypatch.setattr(ar, "export_plot_data", lambda *a, **kw: data)
    monkeypatch.setattr(ar, "build_rows", lambda *a, **kw: [{"experiment": "changed"}])
    output = tmp_path / "summary.csv"
    output.write_text("original")
    monkeypatch.setattr(sys, "argv", ["analyze_results", "--raw-dir", str(tmp_path),
                                     "--out-csv", str(output), "--v1-evidence"])
    with pytest.raises(SystemExit) as exc:
        ar.main()
    assert exc.value.code == 2
    assert output.read_text() == "original"


def test_labeled_csv_keeps_every_archived_value():
    import csv
    with (ROOT / "results/eval_summary.csv").open(newline="", encoding="utf-8") as f:
        archived = list(csv.DictReader(f))
    tracked = (ROOT / "results/eval_summary_v2.csv").read_bytes().decode("utf-8")
    assert tracked == ar.csv_text(ar.current_schema(archived), ar.CURRENT_FIELDS)
    labeled = list(csv.DictReader(tracked.splitlines()))
    assert len(labeled) == len(archived) and "Phase" not in tracked
    for old, new in zip(archived, labeled):
        for name in ar.FIELDS:
            if name in ("status", "notes", "drops_total"):
                continue
            assert new[ar.RENAMED.get(name, name)] == old[name]
        lost, drops = new["lost_acked"], new["drops_total"]
        assert (lost, drops) == ((old["drops_total"], "") if old["experiment"] == "F6"
                                 else ("", old["drops_total"]))


def test_labeled_csv_requires_archived_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["analyze", "--raw-dir", str(tmp_path),
                                     "--labeled-csv", str(tmp_path / "labeled.csv")])
    with pytest.raises(SystemExit) as exc:
        ar.main()
    assert exc.value.code == 2 and not list(tmp_path.iterdir())


def test_custom_ramp_keeps_legend(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    import plot_graphs as pg
    figures = []
    with monkeypatch.context() as patch:
        patch.setattr(pg.plt, "close", lambda fig: figures.append(fig))
        pg.plot_e1b([{"mode_id": "custom", "rate_req_evps": 1000,
                      "committed_evps": 990}], tmp_path)
    fig = figures[-1]
    ax = fig.axes[0]
    assert "custom" in [label.get_text() for label in ax.get_legend().get_texts()]
    assert "Pi 5" not in ax.get_title()
    pg.plt.close(fig)


@pytest.mark.parametrize("payload", [
    '{"case":"F6","mode":"none"}',
    'job\t{"mode": "none", "case" : "F6"}',
])
def test_f6_log_json_layout(tmp_path, payload):
    log = tmp_path / "ci.log"
    log.write_text('noise\n{"case":"F5"}\n' + payload + '\n')
    assert ar.parse_f6_ci_log(log) == [{"case": "F6", "mode": "none"}]


@pytest.mark.parametrize("tool", ["analyze_results", "plot_graphs"])
@pytest.mark.parametrize("problem", ["missing", "empty", "missing-log", "empty-log", "broken-log"])
def test_invalid_input_preserves_outputs(tmp_path, monkeypatch, tool, problem):
    if tool == "plot_graphs":
        pytest.importorskip("matplotlib")
        import plot_graphs as app
    else:
        app = ar
    raw = tmp_path / "raw"
    if problem != "missing":
        raw.mkdir()
    csv = tmp_path / "results.csv"
    csv.write_text("keep")
    figures = tmp_path / "figures"
    args = [tool, "--raw-dir", str(raw)]
    args += ["--out-dir", str(figures)] if tool == "plot_graphs" else ["--out-csv", str(csv)]
    if problem.endswith("-log"):
        log = tmp_path / "ci.log"
        if problem != "missing-log":
            log.write_text('{"case":"F6",' if problem == "broken-log" else "noise")
        args += ["--f6-log", str(log)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        app.main()
    assert exc.value.code == 2
    assert csv.read_text() == "keep"
    assert not figures.exists()


@pytest.mark.parametrize("values,expected,hatched", [
    ([10, 20, None], 20, False),
    ([10, 20, 30, None], 25, False),
    ([10, None], (10 + ar.HIST_RANGE_LIMIT_MS) / 2, True),
    ([10, None, None], ar.HIST_RANGE_LIMIT_MS, True),
])
def test_mixed_p99_plot(tmp_path, monkeypatch, values, expected, hatched):
    pytest.importorskip("matplotlib")
    import plot_graphs as pg
    rows = [dict(mode_id="batch", committed_evps=100, p99_ms=v, p99_overflow=v is None)
            for v in values]
    figures = []
    with monkeypatch.context() as patch:
        patch.setattr(pg.plt, "close", lambda fig: figures.append(fig))
        pg.plot_e1(rows, tmp_path)
    fig = figures[-1]
    bar = fig.axes[1].patches[0]
    assert bar.get_height() == pytest.approx(expected)
    assert bool(bar.get_hatch()) == hatched
    pg.plt.close(fig)


def test_empty_plot_dataset_preserves_output(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    import plot_graphs as pg
    data = tmp_path / "empty.json"
    data.write_text("{}")
    out = tmp_path / "plots"
    monkeypatch.setattr(sys, "argv", ["plot", "--plot-data", str(data), "--out-dir", str(out)])
    with pytest.raises(SystemExit) as exc:
        pg.main()
    assert exc.value.code == 2
    assert not out.exists()


def test_partial_f6_report_is_usable(tmp_path, monkeypatch):
    log = tmp_path / "ci.log"
    log.write_text('2026-12-21 {"bad_records":0,"duplicates":0,"oracle":8,'
                   '"lost_pre_drop":2,"mode":"none","case":"F6"}')
    data = tmp_path / "plot.json"
    monkeypatch.setattr(sys, "argv", ["analyze", "--raw-dir", str(tmp_path), "--f6-log", str(log),
                                     "--out-csv", str(tmp_path / "results.csv"),
                                     "--out-plot-data", str(data)])
    ar.main()
    trials = json.loads(data.read_text())["f6"]
    assert len(trials) == 1 and trials[0]["lost_pre_drop_sum"] == 2


@pytest.mark.parametrize("alias", ["direct", "relative", "symlink", "hardlink", "log",
                                   "state", "same-output", "linked-outputs"])
def test_report_aliases_preserve_evidence(tmp_path, monkeypatch, alias):
    raw = tmp_path / "e1.jsonl"
    raw.write_text('{"mode_id":"none","status":"timeout"}')
    state = tmp_path / "state.json"
    state.write_text("{}")
    log = tmp_path / "trials.log"
    log.write_text(json.dumps(dict(case="F6", mode="none", lost_pre_drop=1, oracle=2,
                                   duplicates=0, bad_records=0)))
    csv = tmp_path / "summary.csv"
    csv.write_text("previous")
    plot = tmp_path / "plot.json"
    if alias == "direct":
        csv = raw
    elif alias == "relative":
        (tmp_path / "sub").mkdir()
        csv = tmp_path / "sub" / ".." / raw.name
    elif alias == "symlink":
        plot.symlink_to(raw)
    elif alias == "hardlink":
        plot.hardlink_to(raw)
    elif alias == "log":
        plot = log
    elif alias == "state":
        csv = state
    elif alias == "same-output":
        plot = csv
    elif alias == "linked-outputs":
        plot.hardlink_to(csv)
    before = {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["analyze", "--raw-dir", str(tmp_path),
                                     "--f6-log", str(log), "--out-csv", str(csv),
                                     "--out-plot-data", str(plot)])
    with pytest.raises(SystemExit) as exc:
        ar.main()
    assert exc.value.code == 2
    assert {p: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before


def test_report_staging_failure_and_replacement(tmp_path):
    first, second = tmp_path / "summary.csv", tmp_path / "plot.json"
    first.write_text("original")
    second.write_text("original")
    with pytest.raises(OSError):
        ar.write_reports([(first, "changed"), (second / "child", "invalid")])
    assert first.read_text() == second.read_text() == "original"
    assert set(tmp_path.iterdir()) == {first, second}
    ar.write_reports([(first, "header\n"), (second, "{}\n")])
    assert first.read_bytes() == b"header\n"
    assert second.read_bytes() == b"{}\n"
    assert set(tmp_path.iterdir()) == {first, second}


@pytest.mark.parametrize("source", ["jsonl", "state", "both", "failed-with-writer"])
def test_e1_failed_attempt_accounting(tmp_path, source):
    good = dict(mode_id="none", run_id="E1-none-r0", logical_bytes=64,
                block_bytes=512, write_amp=8,
                producer=dict(offered=1, enqueued=1, elapsed_s=1, dropped=0),
                writer=dict(committed=1, committed_evps=20, pad_records=0, seal_max_ns=1,
                            commit_overflow=0, write_ret_p99_ns=3000000))
    failed = dict(mode_id="none", run_id="E1-none-r1", status="timeout",
                  block_bytes=10000, logical_bytes=500)
    rows = [good]
    if source == "failed-with-writer":
        failed["writer"] = {"committed_evps": 999}
    if source != "state":
        rows.append(failed)
    if source in ("state", "both"):
        entry = dict(run_id=failed["run_id"], status="timeout", logical_bytes_estimated=500,
                     block_bytes=10000)
        (tmp_path / "state.json").write_text(json.dumps({"failed_runs": [entry]}))
    raw = tmp_path / "e1.jsonl"
    raw.write_text("\n".join(map(json.dumps, rows)))
    row, = ar.build_rows(tmp_path)
    assert row["status"] == "partial" and row["trials"] == 2
    assert row["logical_bytes_measured"] == 64 and row["logical_bytes_estimated"] == 500
    assert row["block_bytes_measured"] == 10512
    assert float(row["committed_evps_med"]) == 20
    assert float(row["write_ret_p99_ms_med"]) == 3
    assert "1 rep)" in row["notes"] and "1 incomplete" in row["notes"]
    assert len(ar.export_plot_data(tmp_path)["e1"]) == 1


def test_e1_unknown_block_count_is_disclosed(tmp_path):
    entry = dict(run_id="E1-fsync-batch1-r0", status="timeout", logical_bytes_estimated=500,
                 block_bytes=None, block_unknown=True)
    (tmp_path / "state.json").write_text(json.dumps({"failed_runs": [entry]}))
    row, = ar.build_rows(tmp_path)
    assert row["mode"] == "fsync-batch1" and "1 unknown" in row["notes"]


@pytest.mark.parametrize("change", [{"error": "cleanup failed"}, {"status": "failed"},
                                    {"mode": "unknown"}, {"lost_pre_drop": 2}])
def test_invalid_f6_in_partial_log(tmp_path, change):
    log = tmp_path / "ci.log"
    trial = dict(case="F6", mode="none", seed=99, trial=2, lost_pre_drop=1,
                 oracle=10, duplicates=0, bad_records=0)
    log.write_text(json.dumps(trial) + "\n" + json.dumps(dict(trial, **change)))
    for report in (ar.build_rows, ar.export_plot_data):
        with pytest.raises(ValueError, match="failed|unsupported|duplicate"):
            report(tmp_path, log)


def test_distinct_f6_identities_in_partial_log(tmp_path):
    log = tmp_path / "ci.log"
    trial = dict(case="F6", mode="none", seed=1, trial=0, lost_pre_drop=1,
                 oracle=10, duplicates=0, bad_records=0)
    records = [trial, dict(trial, seed=2), dict(trial, mode="naive"), dict(trial, trial=1)]
    log.write_text("\n".join(map(json.dumps, records)))
    assert sum(r["trials"] for r in ar.build_rows(tmp_path, log)) == 4


@pytest.mark.parametrize("storage,label", [
    ("tmpfs", "pi_tmpfs"), ("card_ext4", "pi_microsd_ext4"), ("other", "unknown"),
    (None, "unknown"),
])
def test_storage_and_duration_from_evidence(tmp_path, storage, label):
    rec = dict(mode_id="none", storage=storage, logical_bytes=64, block_bytes=0,
               write_amp=None, rate_req_evps=10, duration_req_s=3, stress_cmd=None,
               producer=dict(offered=1, enqueued=1, elapsed_s=3, dropped=0, enq_p50_ns=1,
                             enq_p99_ns=1, enq_p999_ns=1, enq_max_ns=1),
               writer=dict(committed=1, committed_evps=1, elapsed_s=3, pad_records=0,
                           seal_max_ns=1, commit_overflow=0, write_ret_p99_ns=1),
               recover_rc=0, governor_start=None, governor_end=None, throttled_start=None,
               throttled_end=None, temp_start_c=None, temp_peak_c=None, temp_end_c=None)
    for name in ("e1", "e1b", "e4"):
        (tmp_path / f"{name}.jsonl").write_text(json.dumps(rec))
    e1, ramp, soak = ar.build_rows(tmp_path)
    assert all(row["evidence_type"] == label for row in (e1, ramp, soak))
    assert ramp["notes"].startswith("3s ")
    assert soak["mode"] == "soak-3s-no-stress"
    assert "16-seg" not in soak["notes"]
    assert ("tbw_1x_pct" in soak["notes"]) == (storage == "card_ext4")


def test_mixed_storage_and_unknown_attempts(tmp_path):
    rows = [dict(mode_id="none", status="timeout", storage=s) for s in ("tmpfs", "card_ext4")]
    path = tmp_path / "e1.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    assert ar.build_rows(tmp_path)[0]["evidence_type"] == "mixed"
    path.write_text(json.dumps({"mode_id": "none", "status": "timeout"}))
    assert ar.build_rows(tmp_path)[0]["evidence_type"] == "unknown"


def test_legacy_and_missing_soak_metadata():
    record = {"producer_cmd": ["bb_producer", "--duration", "30"], "stress_cmd": ["stress-ng"]}
    assert ar.soak_label(record) == "soak-30s-stress"
    assert ar.soak_label({}) == "soak-unknown-duration-unknown-stress"
