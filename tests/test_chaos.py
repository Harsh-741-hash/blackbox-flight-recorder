"""Small fixtures only. No mounts, devices, or root privileges in pytest."""
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
from tempfile import TemporaryDirectory

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chaos"))
import fault_inject as fi
import f6_runner as f6


@pytest.fixture
def trial():
    with TemporaryDirectory(dir=fi.RAM) as folder:
        t = fi.Trial(Path(folder), "test", 12345, 0, "batch100")
        try:
            yield t
        finally:
            t.cleanup()


def test_plan():
    assert fi.crc32c(b"123456789") == 0xe3069283
    assert len(list(fi.schedule(False))) == 230
    assert len(list(fi.schedule(True))) == 17
    assert len(f6.F6_MODES) == 4
    assert list(fi.schedule(False, "F1", 19, "naive")) == [("F1", "naive", 19)]


def test_seed(trial):
    other = fi.Trial(trial.root, "test", 12345, 0, "batch100")
    assert trial.rng.random() == other.rng.random()
    assert other.ring != trial.ring


@pytest.mark.parametrize("seqs", [[1, 3, 4], [1, 1, 3], [2, 1, 3], [1, 2]])
def test_last_sequence_is_insufficient(seqs):
    with pytest.raises(fi.Failure):
        fi.verify_prefix(seqs, 3)


@pytest.mark.parametrize("raw", [b"", b"synced_seq=0\n", b"synced_seq=3",
                                  b"synced_seq=4\nsynced_seq=2\n", b"synced_seq=5\ntruncated"])
def test_oracle_fails_closed(raw):
    with pytest.raises(fi.Failure):
        f6.oracle_value(raw)


def test_pre_drop_cutoff():
    sidecar = b"synced_seq=100\nsynced_seq=107\n"
    cutoff = f6.oracle_value(sidecar)
    assert cutoff == 107
    assert f6.oracle_value(sidecar + b"synced_seq=210\n") > cutoff
    fi.verify_prefix(list(range(1, 108)), cutoff)


def test_ci_gate():
    env = dict(BB_F6_PROBE="passed", GITHUB_ACTIONS="true", BB_HOST="github-hosted",
               GITHUB_EVENT_NAME="push", GITHUB_REF="refs/heads/main")
    assert f6.hosted(env)
    for key in env:
        assert not f6.hosted({k: v for k, v in env.items() if k != key})
    assert not f6.hosted(dict(env, GITHUB_EVENT_NAME="pull_request"))
    assert not f6.hosted(dict(env, BB_HOST="self-hosted"))
    script = Path(f6.__file__).with_name("f6_dm_flakey.sh")
    check = sp.run(["bash", script, "--check"], capture_output=True, timeout=5)
    assert check.returncode == 0 and b"0 executed" in check.stdout
    blocked = sp.run(["bash", script], capture_output=True, timeout=5, env={"PATH": os.environ["PATH"]})
    assert blocked.returncode != 0 and b"requires the probed" in blocked.stderr


def test_stop_timeout_cleanup(trial):
    child = trial.writer()
    fi.stop_process(child)
    with pytest.raises(fi.Failure, match="timeout"):
        trial.finish(child, timeout=.03)
    assert child.returncode == -signal.SIGKILL and not trial.children


def test_invalid_command_never_passes(trial):
    with pytest.raises(fi.Failure):
        trial.finish(trial.start("--invalid", role="producer"))
    assert trial.data["processes"][0]["rc"] != 0


def fixture(trial):
    trial.finish(trial.producer(100, 10000))
    trial.finish(trial.writer())
    return next(trial.directory.glob("*.wal")), fi.source_slots(trial.ring)


def test_payload_oracle_detects_crc_valid_damage(trial):
    wal, source = fixture(trial)
    data = bytearray(wal.read_bytes())
    data[64 + 27] ^= 8
    data[124:128] = fi.crc32c(data[64:124]).to_bytes(4, "little")
    wal.write_bytes(data)
    assert trial.recover()["exit_code"] == 0
    with pytest.raises(fi.Failure, match="bad=1"):
        fi.inspect(trial.directory, source=source)


def test_missing_interior_ack_rejected_after_remount(trial):
    wal, source = fixture(trial)
    data = wal.read_bytes()
    wal.write_bytes(data[:128] + data[192:])
    with pytest.raises(fi.Failure, match="prefix"):
        f6.validate_recovery(trial, 90, source)


def test_recovered_prefix_and_tail(trial):
    wal, source = fixture(trial)
    wal.write_bytes(wal.read_bytes()[:-17])
    assert f6.validate_recovery(trial, 95, source) == 0
    assert trial.data["unique"] == 99 and trial.data["discarded"] == 47


def test_raw_baseline_measures_damage(trial):
    trial.mode = "naive"
    wal, source = fixture(trial)
    data = bytearray(wal.read_bytes())
    data[4] ^= 1
    wal.write_bytes(data[:-1])
    assert f6.validate_recovery(trial, 100, source) == 2
    assert trial.data["bad_records"] == 1 and trial.data["torn_bytes"] == 63


@pytest.mark.parametrize("gap", [False, True])
def test_drop_accounting(trial, gap):
    wal, _ = fixture(trial)
    if gap:
        data = wal.read_bytes()
        wal.write_bytes(data[:128] + data[192:])
    r = trial.recover(codes=(2,) if gap else (0,))
    delivered = 100 - int(gap)
    lost = 110 - delivered
    p = dict(enqueued=delivered, dropped=lost, offered=110, last_offered_seq=110)
    fi.overload(p, r, delivered, delivered, lost)
    for bad in (dict(dup_seqs=1), dict(crc_errors=1), dict(missing_events=10),
                dict(exit_code=3), dict(unique_telemetry_records=delivered - 1)):
        with pytest.raises(fi.Failure):
            fi.overload(p, dict(r, **bad), delivered, delivered, lost)


@pytest.mark.parametrize("variant", [0, 1, 2])
def test_synthetic_corruption(trial, variant):
    trial.index = variant
    trial.damage("F3")
    assert trial.data["strict"] == 3


def test_failed_order_is_not_a_pass(tmp_path):
    d = tmp_path
    a = d / "bb_seg_000001.wal"
    b = d / "bb_seg_000002.wal"
    directory = f"fsync(3<{d}>) = 0"
    lines = [
        f'openat(0, "{a}", O_CREAT) = 4',
        directory,
        f'write(4<{a}>, "...", 8256) = 8256',
        f"fdatasync(4<{a}>) = 0",
        f'openat(0, "{b}", O_CREAT) = 4',
        directory,
        f'write(4<{b}>, "...", 8256) = 8256',
        f"fdatasync(4<{b}>) = 0",
        f'unlinkat(0, "{a}", 0) = 0',
        directory,
    ]
    fi.validate_trace("\n".join(lines), d, 2, 1)
    # Deleting any required line must fail
    for i in range(len(lines)):
        with pytest.raises(fi.Failure):
            fi.validate_trace("\n".join(lines[:i] + lines[i + 1:]), d, 2, 1)
    # Any failed syscall must fail
    with pytest.raises(fi.Failure):
        fi.validate_trace("\n".join(lines).replace(" = 0", " = -1 EIO"), d, 2, 1)
    # Failed telemetry write (ENOSPC) must fail
    with pytest.raises(fi.Failure):
        fi.validate_trace("\n".join(lines).replace(" = 8256", " = -1 ENOSPC"), d, 2, 1)
    # Header-only (64 B) replacement segment must fail
    hdr_only = [ln.replace("8256", "64") if f"<{b}>" in ln and "8256" in ln else ln for ln in lines]
    with pytest.raises(fi.Failure, match="genuine telemetry"):
        fi.validate_trace("\n".join(hdr_only), d, 2, 1)
    # PAD-only (4096 B) replacement segment must fail
    pad_only = [ln.replace("8256", "4096") if f"<{b}>" in ln and "8256" in ln else ln for ln in lines]
    with pytest.raises(fi.Failure, match="genuine telemetry"):
        fi.validate_trace("\n".join(pad_only), d, 2, 1)
    # Premature unlink BEFORE replacement fdatasync must fail
    premature = [
        f'openat(0, "{a}", O_CREAT) = 4',
        directory,
        f'write(4<{a}>, "...", 8256) = 8256',
        f"fdatasync(4<{a}>) = 0",
        f'openat(0, "{b}", O_CREAT) = 4',
        directory,
        f'unlinkat(0, "{a}", 0) = 0',
        f'write(4<{b}>, "...", 8256) = 8256',
        f"fdatasync(4<{b}>) = 0",
        directory,
    ]
    with pytest.raises(fi.Failure, match="premature unlink"):
        fi.validate_trace("\n".join(premature), d, 2, 1)
    # Out-of-order fdatasync before write must fail
    ooo = [
        f'openat(0, "{a}", O_CREAT) = 4',
        directory,
        f"fdatasync(4<{a}>) = 0",
        f'write(4<{a}>, "...", 8256) = 8256',
        f'openat(0, "{b}", O_CREAT) = 4',
        directory,
        f'write(4<{b}>, "...", 8256) = 8256',
        f"fdatasync(4<{b}>) = 0",
        f'unlinkat(0, "{a}", 0) = 0',
        directory,
    ]
    with pytest.raises(fi.Failure):
        fi.validate_trace("\n".join(ooo), d, 2, 1)
    # Duplicate premature unlink (early unlink + later unlink) must still fail
    dup_unlink = lines[:6] + [f'unlinkat(0, "{a}", 0) = 0'] + lines[6:]
    with pytest.raises(fi.Failure, match="premature unlink"):
        fi.validate_trace("\n".join(dup_unlink), d, 2, 1)
    # Explicit min_bytes matching full F4 1 MiB segment must reject tiny 8256 B write
    with pytest.raises(fi.Failure, match="genuine telemetry"):
        fi.validate_trace("\n".join(lines), d, 2, 1, min_bytes=1048576)


def test_failed_evidence_preserved(tmp_path, monkeypatch):
    def fail(t):
        raise fi.Failure("injected failure")
    monkeypatch.setattr(fi.Trial, "burst", fail)
    with pytest.raises(fi.Failure):
        fi.trial_run(tmp_path, "F5", "none", 0, 999, True)
    report = json.loads(next(tmp_path.glob("*/trial.json")).read_text())
    assert "injected failure" in report["error"] and report["seed"] == 999


def test_only_one_overlap_at_published_tail():
    fi.verify_replay([1, 2, 3, 3, 4], 2, 4)
    for wrong in ([1, 2, 2, 3, 4], [1, 3, 2, 4], [1, 2, 4]):
        with pytest.raises(fi.Failure):
            fi.verify_replay(wrong, 2, 4)


@pytest.mark.parametrize("exc", [InterruptedError, TimeoutError, fi.Failure])
def test_f6_partial_attach_cleanup(trial, monkeypatch, exc):
    calls = []
    def broken(self):
        calls.append("attach")
        raise exc("injected")
    monkeypatch.setattr(f6.Mapping, "attach", broken)
    monkeypatch.setattr(f6.Mapping, "detach", lambda self: calls.append("detach"))
    with pytest.raises(exc):
        with f6.disposable(trial):
            pytest.fail("entered after failed attach")
    assert calls == ["attach", "detach"]


def test_f6_mismatched_loop_refused(trial, monkeypatch):
    m = f6.Mapping(trial)
    m.loop = "/dev/loop123"
    calls = []
    def mismatch(t, *args):
        calls.append(args)
        return "wrong-backing-file"
    monkeypatch.setattr(f6, "execute", mismatch)
    with pytest.raises(fi.Failure, match="unrelated"):
        m.detach()
    assert len(calls) == 1 and "-d" not in calls[0]


def test_f6_no_flush_during_activation(trial, monkeypatch):
    m = f6.Mapping(trial)
    m.loop = "/dev/loop123"
    calls = []
    def record(action, *args):
        calls.append((action, *args))
        return "drop_writes"
    monkeypatch.setattr(m, "dm", record)
    m.reload(True)
    assert [c[0] for c in calls] == ["load", "suspend", "resume", "table"]
    assert calls[0][-1].endswith("1 drop_writes")
    assert "--noflush" in calls[1] and "--nolockfs" in calls[1]


def test_f6_missing_synced_file_rejected(trial):
    _, source = fixture(trial)
    for wal in trial.directory.glob("*.wal"):
        wal.unlink()
    with pytest.raises(fi.Failure, match="prefix"):
        f6.validate_recovery(trial, 95, source)



def test_duration_excludes_end_slot(trial):
    # The former loop woke at 100 ms and generated a second event despite
    # the 40 ms deadline. A late wakeup must not create a new offer.
    result = trial.finish(trial.producer(None, 10, .04))
    assert result["offered"] == result["enqueued"] == 1
    assert fi.counters(trial.ring) == (1, 0, 0)
