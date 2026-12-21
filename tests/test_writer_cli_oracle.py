"""Regression tests for writer startup, recovery and fault handling."""
import json
import os
from pathlib import Path
import signal
import struct
import subprocess as sp
from tempfile import TemporaryDirectory
import time
import uuid

import pytest

BIN = Path(__file__).resolve().parents[1] / "build"
RAM = Path("/dev/shm")


def counters(path):
    with path.open("rb") as f:
        data = f.read(200)
    return tuple(struct.unpack_from("<Q", data, off)[0] for off in (64, 128, 192))


def stop_proc(proc):
    proc.send_signal(signal.SIGSTOP)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        pid, status = os.waitpid(proc.pid, os.WUNTRACED | os.WNOHANG)
        if pid:
            assert os.WIFSTOPPED(status), f"exited before SIGSTOP: {status}"
            return
        time.sleep(0.001)
    pytest.fail("SIGSTOP timed out")


@pytest.fixture
def ring():
    path = RAM / ("bb_p4fix_" + uuid.uuid4().hex)
    procs = []

    def launch(role, *args):
        p = sp.Popen([BIN / ("bb_" + role), "--name", "/" + path.name, *args],
                     stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        procs.append(p)
        return p

    try:
        yield path, launch
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.communicate(timeout=5)
        path.unlink(missing_ok=True)


def wait_tail(path, minimum, writer, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if writer.poll() is not None:
            pytest.fail(f"writer exited prematurely: {writer.communicate()}")
        if path.exists() and path.stat().st_size >= 200 and counters(path)[1] >= minimum:
            return
        time.sleep(0.002)
    pytest.fail(f"writer did not reach tail={minimum}")


def finish(proc, timeout=10.0):
    out, err = proc.communicate(timeout=timeout)
    assert proc.returncode == 0, f"rc={proc.returncode} out={out} err={err}"
    return json.loads(out)


def strict(directory, expected_unique=None, expected_epochs=None):
    r = sp.run([BIN / "bb_recover", "--dir", directory, "--strict", "--json"],
               capture_output=True, text=True, timeout=8)
    assert r.returncode == 0, f"strict failed: {r.returncode} {r.stdout} {r.stderr}"
    data = json.loads(r.stdout)
    if expected_unique is not None:
        assert data["unique_telemetry_records"] == expected_unique
    if expected_epochs is not None:
        assert data["epochs"] == expected_epochs
    assert data["crc_errors"] == 0 and data["zero_holes"] == 0 and data["dup_seqs"] == 0
    return data


# ---- Finding 1: Oracle path cannot overwrite existing files/WAL/symlinks/hardlinks ----

@pytest.mark.parametrize("role", ["writer", "naive_writer"])
@pytest.mark.parametrize("kind", ["wal", "discarded", "other", "symlink", "hardlink"])
def test_oracle_refuses_overwrite_and_preserves_bytes(ring, role, kind):
    _, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        root = Path(d)
        wal_dir = root / "wal"
        wal_dir.mkdir()
        finish(launch("producer", "--count", "10", "--epoch", "101"))
        finish(launch("writer", "--dir", wal_dir))
        seg1 = wal_dir / "bb_seg_000001.wal"
        orig_wal = seg1.read_bytes()
        assert len(orig_wal) == 704

        disc = wal_dir / "bb_seg_000001.wal.discarded"
        disc.write_bytes(b"DISCARDED_EVIDENCE")
        other = root / "unrelated.txt"
        other.write_bytes(b"KEEP_ME")

        if kind == "wal":
            target = seg1
        elif kind == "discarded":
            target = disc
        elif kind == "other":
            target = other
        elif kind == "symlink":
            target = root / "oracle_link.log"
            target.symlink_to(seg1)
        else:
            target = root / "oracle_hardlink.log"
            os.link(seg1, target)

        finish(launch("producer", "--count", "5", "--epoch", "102"))
        bad = launch(role, "--dir", wal_dir, "--oracle", target, "--wait-ring", "1000")
        _, err = bad.communicate(timeout=5)
        assert bad.returncode != 0, f"{role} unexpectedly accepted oracle={kind}"
        assert err.strip() != ""

        # Byte-for-byte preservation & STRICT recovery still clean
        assert seg1.read_bytes() == orig_wal
        assert disc.read_bytes() == b"DISCARDED_EVIDENCE"
        assert other.read_bytes() == b"KEEP_ME"
        strict(wal_dir, expected_unique=10, expected_epochs=1)


# ---- Finding 2: Naive writer never overwrites existing recordings ----

def test_naive_writer_preserves_existing_segments(ring):
    _, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        wal_dir = Path(d)
        finish(launch("producer", "--count", "10", "--epoch", "201"))
        finish(launch("writer", "--dir", wal_dir))
        seg1 = wal_dir / "bb_seg_000001.wal"
        orig = seg1.read_bytes()
        assert len(orig) == 704

        finish(launch("producer", "--count", "3", "--epoch", "202"))
        nw = finish(launch("naive_writer", "--dir", wal_dir))
        assert nw["committed"] == 3
        assert seg1.read_bytes() == orig
        seg2 = wal_dir / "bb_seg_000002.wal"
        assert seg2.exists() and seg2.stat().st_size == 192


# ---- Finding 3: Writer does not exit prematurely with slow producers ----

@pytest.mark.parametrize("role", ["writer", "naive_writer"])
def test_slow_producer_no_premature_exit(ring, role):
    path, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        wal_dir = Path(d)
        # No --exit-on-idle flag: must wait for healthy slow producer (1 ev/s, 3 events)
        writer = launch(role, "--dir", wal_dir, "--wait-ring", "5000")
        prod = launch("producer", "--rate", "1", "--count", "3", "--epoch", "301")
        p = finish(prod, timeout=10.0)
        w = finish(writer, timeout=10.0)
        assert p["enqueued"] == 3 and p["dropped"] == 0
        assert counters(path) == (3, 3, 0)
        assert w["committed"] == 3
        if role == "writer":
            strict(wal_dir, expected_unique=3, expected_epochs=1)


def test_explicit_exit_on_idle_terminates_paused_producer(ring):
    path, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        wal_dir = Path(d)
        writer = launch("writer", "--dir", wal_dir, "--exit-on-idle", "200", "--wait-ring", "3000")
        prod = launch("producer", "--rate", "1", "--count", "5", "--epoch", "302")
        wait_tail(path, 1, writer)
        w = finish(writer, timeout=5.0)
        prod.terminate()
        prod.communicate(timeout=5.0)
        assert w["committed"] == 1
        assert counters(path)[1] == 1


# ---- Finding 4: Producer restart & epoch handoff race (deterministic) ----

@pytest.mark.parametrize("mode", ["fdatasync-batch", "odirect"])
def test_producer_restart_epoch_handoff_under_sigstop(ring, mode):
    path, launch = ring
    base = RAM if mode != "odirect" else None
    with TemporaryDirectory(dir=base) as d:
        wal_dir = Path(d)
        writer = launch("writer", "--dir", wal_dir, "--mode", mode,
                        "--sync-ms", "60000", "--batch", "75", "--exit-on-idle", "0")
        # Run a slow producer so writer attaches and holds p1's ring while still live
        p1 = launch("producer", "--count", "10", "--rate", "10", "--epoch", "401")
        if mode == "odirect":
            # Wait until producer has emitted at least 3 records and writer has started staging
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if path.exists() and counters(path)[0] >= 3:
                    break
                time.sleep(0.01)
            time.sleep(0.05)
        else:
            wait_tail(path, 3, writer)

        stop_proc(writer)
        # Let p1 finish cleanly (producer_done=1) while writer is frozen on p1's old mapping
        finish(p1, timeout=5.0)
        # Replacement producer creates new epoch with LOWER sequence numbers (1..7)
        p2 = finish(launch("producer", "--count", "7", "--epoch", "402"))
        assert p2["enqueued"] == 7 and counters(path) == (7, 0, 0)
        writer.send_signal(signal.SIGCONT)

        w = finish(writer, timeout=8.0)
        assert counters(path) == (7, 7, 0)
        assert w["committed"] == 17
        assert w["write_ret_count"] == 17 and w["commit_count"] == 17
        strict(wal_dir, expected_unique=17, expected_epochs=2)


# ---- Finding 5: Naive writer rotation failure does not SIGSEGV ----

def test_naive_writer_rotation_failure_no_segfault(ring):
    path, launch = ring
    if os.geteuid() == 0:
        pytest.skip("chmod 0555 does not deny root")
    with TemporaryDirectory(dir=RAM) as d:
        wal_dir_ro = Path(d) / "ro"
        wal_dir_ro.mkdir()
        # Slow producer (4 ev/s): writer opens seg 1 and writes first 2 records,
        # giving a deterministic ~250 ms gap before record 3 triggers rotation to seg 2.
        prod = launch("producer", "--count", "6", "--rate", "4", "--epoch", "501")
        writer = launch("naive_writer", "--dir", wal_dir_ro, "--batch", "2", "--seg-bytes", "128",
                        "--exit-on-idle", "0")
        wait_tail(path, 2, writer)
        stop_proc(writer)
        finish(prod, timeout=5.0)
        os.chmod(wal_dir_ro, 0o555)
        try:
            writer.send_signal(signal.SIGCONT)
            out, err = writer.communicate(timeout=5.0)
        finally:
            os.chmod(wal_dir_ro, 0o755)
        assert writer.returncode == 1, f"expected clean exit 1, got {writer.returncode} ({err})"
        assert writer.returncode != -signal.SIGSEGV
        res = json.loads(out)
        assert res["rc"] == 1
        assert counters(path)[1] == res["committed"]


# ---- Finding 6: Strict numeric CLI parsing ----

@pytest.mark.parametrize("role,flag,bad_val", [
    ("writer", "--max-segments", "oops"),
    ("writer", "--max-segments", "-1"),
    ("writer", "--max-segments", "4abc"),
    ("writer", "--max-segments", ""),
    ("writer", "--max-segments", "99999999999999999999"),
    ("writer", "--sync-ms", "0"),
    ("writer", "--sync-ms", "bad"),
    ("writer", "--batch", "0"),
    ("writer", "--batch", "1025"),
    ("writer", "--seg-bytes", "100"),
    ("writer", "--exit-on-idle", "-5"),
    ("writer", "--wait-ring", "12x"),
    ("writer", "--cpu", "-1"),
    ("producer", "--rate", "0"),
    ("producer", "--rate", "fast"),
    ("producer", "--duration", "NaN"),
    ("producer", "--duration", "inf"),
    ("producer", "--duration", "-1.0"),
    ("producer", "--duration", "1.5s"),
    ("producer", "--count", "0"),
    ("producer", "--epoch", "bad"),
    ("producer", "--continue-seq", "-2"),
    ("naive_writer", "--batch", "0"),
    ("naive_writer", "--seg-bytes", "oops"),
    ("naive_writer", "--exit-on-idle", "bad"),
    ("recover", "--dump-last", "oops"),
    ("recover", "--dump-last", "-1"),
])
def test_invalid_numeric_cli_rejected(ring, role, flag, bad_val):
    _, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        cmd = [BIN / ("bb_" + role)]
        if role != "recover":
            cmd += ["--name", "/" + ring[0].name]
        if role != "producer":
            cmd += ["--dir", d]
        cmd += [flag, bad_val]
        r = sp.run(cmd, capture_output=True, text=True, timeout=5)
        assert r.returncode != 0, f"{role} {flag} {bad_val!r} should have failed"
        assert list(Path(d).iterdir()) == [], "invalid CLI args must not touch WAL dir"


# ---- Hardening: Zero-TOCTOU oracle fd ownership & failure cleanup ----

def test_oracle_single_exclusive_open_no_toctou(ring):
    path, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        # 1) Traced run: disable LeakSanitizer ONLY for the incompatible strace subprocess
        #    while keeping ASan and UBSan enabled.
        wal_dir = Path(d) / "wal"
        oracle = Path(d) / "oracle.txt"
        trace = Path(d) / "oracle.trace"
        finish(launch("producer", "--count", "4", "--epoch", "601"))
        traced_env = os.environ.copy()
        asan_opts = traced_env.get("ASAN_OPTIONS", "")
        if asan_opts:
            parts = [p for p in asan_opts.split(":") if p and not p.startswith("detect_leaks=")]
            parts.append("detect_leaks=0")
            traced_env["ASAN_OPTIONS"] = ":".join(parts)
        cmd = [
            "strace", "-qq", "-e", "trace=openat,unlink,unlinkat", "-o", str(trace),
            str(BIN / "bb_writer"),
            "--name", f"/{path.name}", "--dir", str(wal_dir), "--oracle", str(oracle),
            "--mode", "fdatasync-batch", "--exit-on-idle", "100",
        ]
        res = sp.run(cmd, text=True, capture_output=True, timeout=8.0, env=traced_env)
        assert res.returncode == 0, res.stderr
        t = trace.read_text()
        opens = [ln for ln in t.splitlines() if "openat(" in ln and str(oracle) in ln]
        unlinks = [ln for ln in t.splitlines() if ln.startswith(("unlink(", "unlinkat(")) and str(oracle) in ln]
        assert len(opens) == 1 and "O_EXCL" in opens[0], f"expected 1 O_EXCL openat, got {opens}"
        assert unlinks == [], f"unexpected oracle unlink during healthy run: {unlinks}"
        assert oracle.read_text().strip() != ""

        # 2) Equivalent untraced run with inherited environment (preserves full LeakSanitizer coverage).
        wal_dir2 = Path(d) / "wal2"
        oracle2 = Path(d) / "oracle2.txt"
        finish(launch("producer", "--count", "4", "--epoch", "602"))
        cmd2 = [
            str(BIN / "bb_writer"),
            "--name", f"/{path.name}", "--dir", str(wal_dir2), "--oracle", str(oracle2),
            "--mode", "fdatasync-batch", "--exit-on-idle", "100",
        ]
        res2 = sp.run(cmd2, text=True, capture_output=True, timeout=8.0)
        assert res2.returncode == 0, res2.stderr
        assert oracle2.read_text().strip() != ""


@pytest.mark.parametrize("role", ["writer", "naive_writer"])
def test_oracle_safe_close_on_startup_timeout(ring, role):
    _, launch = ring
    with TemporaryDirectory(dir=RAM) as d:
        wal_dir = Path(d) / "wal"
        oracle = Path(d) / "oracle.txt"
        p = launch(role, "--dir", wal_dir, "--oracle", oracle, "--wait-ring", "50")
        p.communicate(timeout=5.0)
        assert p.returncode == 1
        # Failure cleanup closes the fd only (never unlinks by pathname) to eliminate deletion races;
        # the exclusively created oracle file remains safely empty (0 bytes).
        assert oracle.exists() and oracle.stat().st_size == 0
