"""Isolate every ring and WAL. BB_EXT4_DIR selects a real disk for replay."""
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
MODES = ("none", "fdatasync-batch", "fsync-every", "odirect")


@pytest.fixture
def ring():
    path = Path("/dev/shm") / ("bb3b_" + uuid.uuid4().hex)
    children = []

    def launch(role, *args):
        child = sp.Popen([BIN / ("bb_" + role), "--name", "/" + path.name, *args],
                         stdout=sp.PIPE, stderr=sp.PIPE, text=True)
        children.append(child)
        return child

    try:
        yield path, launch
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
        path.unlink(missing_ok=True)


def finish(child):
    out, err = child.communicate(timeout=8)
    assert child.returncode == 0, (out, err)
    return json.loads(out)


def counters(path):
    with path.open("rb") as f:
        data = f.read(136)
    return tuple(struct.unpack_from("<Q", data, off)[0] for off in (64, 128))


def wait_tail(path, minimum, writer):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if writer.poll() is not None:
            pytest.fail(f"premature writer exit {writer.communicate()}")
        try:
            with path.open("rb") as f:
                data = f.read(136)
        except FileNotFoundError:
            time.sleep(0.001)
            continue
        if len(data) >= 136 and struct.unpack_from("<Q", data, 128)[0] >= minimum:
            return
        time.sleep(0.001)
    pytest.fail("writer made no progress")


def strict(directory, count):
    result = sp.run([BIN / "bb_recover", "--dir", directory, "--json"],
                    text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result
    r = json.loads(result.stdout)
    assert r["valid_records"] == r["unique_telemetry_records"] == count
    assert r["dup_seqs"] == r["seq_gaps"] == r["crc_errors"] == 0
    assert r["first_seq"] == 1 and r["last_seq"] == count


def test_real_kill_restart(ring):
    path, launch = ring
    with TemporaryDirectory(dir=os.getenv("BB_EXT4_DIR")) as directory:
        prod = finish(launch("producer", "--count", "75", "--rate", "10000"))
        assert prod["enqueued"] == 75 and counters(path) == (75, 0)
        # One peek sees all 75. Publishing tail=63 proves append returned
        # after staging the other 12. Both automatic flushes are held off.
        args = ("writer", "--dir", directory, "--mode", "odirect", "--batch", "75",
                "--sync-ms", "60000")
        first = launch(*args, "--exit-on-idle", "60000")
        wait_tail(path, 63, first)
        first.kill()
        assert first.wait(timeout=5) == -signal.SIGKILL
        assert counters(path) == (75, 63)
        seg = Path(directory) / "bb_seg_000001.wal"
        prefix = seg.read_bytes()
        assert len(prefix) == 4096
        replay = finish(launch(*args, "--exit-on-idle", "0"))
        assert replay["synchronized"] == replay["written"] == 12
        assert replay["pending"] == 0 and replay["last_synced_seq"] == 75
        assert counters(path) == (75, 75)
        assert seg.read_bytes() == prefix
        strict(directory, 75)
        # Check every byte against the retained SHM slots, excluding PAD.
        slots = path.read_bytes()[256:256 + 75 * 64]
        second = (Path(directory) / "bb_seg_000002.wal").read_bytes()
        assert prefix[64:] + second[64:64 + 12 * 64] == slots


@pytest.mark.parametrize("trial", range(14))
def test_midrun_shutdown(ring, trial):
    sig = signal.SIGTERM if trial < 10 else signal.SIGINT
    mode = MODES[trial % 4]
    path, launch = ring
    with TemporaryDirectory(dir=None if mode == "odirect" else "/dev/shm") as directory:
        writer = launch("writer", "--dir", directory, "--mode", mode, "--sync-ms", "50",
                        "--exit-on-idle", "10000")
        producer = launch("producer", "--rate", "5000", "--duration", "20")
        wait_tail(path, 65 + trial * 3, writer)
        assert producer.poll() is None
        first, second = (producer, writer) if trial % 2 else (writer, producer)
        first.send_signal(sig)
        second.send_signal(sig)
        p, w = finish(producer), finish(writer)
        n = p["enqueued"]
        assert 65 <= n < 100000 and p["dropped"] == 0
        assert counters(path) == (n, n)
        assert w["written"] == w["synchronized"] == w["committed"] == n
        assert w["pending"] == 0 and w["write_ret_count"] == w["commit_count"] == n
        assert w["last_synced_seq"] == n
        strict(directory, n)


def test_lower_sequence_epoch_on_final_seal(ring):
    path, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        oracle = Path(directory) / "oracle"
        writer = launch("writer", "--dir", directory, "--mode", "fdatasync-batch",
                        "--sync-ms", "60000", "--exit-on-idle", "10000", "--oracle", oracle)
        for epoch, count in ((901, 100), (902, 7)):
            p = finish(launch("producer", "--epoch", str(epoch), "--count", str(count)))
            assert p["enqueued"] == count
            wait_tail(path, count, writer)
        writer.terminate()
        w = finish(writer)
        assert w["synchronized"] == 107 and w["last_synced_seq"] == 7
        assert oracle.read_text().splitlines() == ["synced_seq=100", "synced_seq=7"]
        r = json.loads(sp.check_output([BIN / "bb_recover", "--dir", directory], timeout=5))
        assert r["epochs"] == 2 and r["unique_telemetry_records"] == 107


@pytest.mark.parametrize("damage", [b"", bytes(range(25)), bytes(128)])
def test_repaired_empty_restart(ring, damage):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        old = Path(directory) / "bb_seg_000001.wal"
        old.write_bytes(damage)
        finish(launch("producer", "--count", "12"))
        finish(launch("writer", "--dir", directory, "--exit-on-idle", "0"))
        assert not old.exists()
        if damage:
            assert Path(str(old) + ".discarded").read_bytes() == damage
        strict(directory, 12)


def test_stale_writer_first(ring):
    path, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        finish(launch("producer", "--count", "10"))
        finish(launch("writer", "--dir", directory, "--exit-on-idle", "0"))
        assert counters(path) == (10, 10)
        stale = launch("writer", "--dir", directory, "--wait-ring", "100")
        _, err = stale.communicate(timeout=5)
        assert stale.returncode == 1 and "stale completed ring" in err
        w = launch("writer", "--dir", directory, "--exit-on-idle", "10000")
        prod = launch("producer", "--continuous", "--rate", "2000")
        wait_tail(path, 20, w)
        prod.terminate()
        count = finish(prod)["enqueued"]
        w.terminate()
        assert finish(w)["synchronized"] == count


@pytest.mark.parametrize("sealed, final", [
    (b"", b""), (b"", b"partial"), (b"bad", bytes(128)), (bytes(64), b""),
])
def test_corruption_preserves_evidence(ring, sealed, final):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        root = Path(directory)
        original = {"bb_seg_000001.wal": sealed, "bb_seg_000002.wal": final,
                    "bb_seg_000002.wal.discarded": b"existing evidence"}
        for name, data in original.items():
            (root / name).write_bytes(data)
        finish(launch("producer", "--count", "8"))
        repair = sp.run([BIN / "bb_recover", "--dir", directory,
                         "--crash-tolerant", "--repair"], capture_output=True, timeout=5)
        assert repair.returncode == 3
        assert {p.name: p.read_bytes() for p in root.iterdir()} == original
        writer = launch("writer", "--dir", directory, "--exit-on-idle", "0")
        writer.communicate(timeout=5)
        assert writer.returncode == 3
        assert {p.name: p.read_bytes() for p in root.iterdir()} == original


@pytest.mark.parametrize("pad", [False, True])
@pytest.mark.parametrize("epoch, carry", [(22, 0), (11, 10)])
def test_empty_epoch_metadata(ring, pad, epoch, carry):
    _, launch = ring
    with TemporaryDirectory() as directory:
        def record(session, count, prev):
            finish(launch("producer", "--epoch", str(session), "--count", str(count),
                          "--continue-seq", str(prev)))
            finish(launch("writer", "--dir", directory, "--exit-on-idle", "0",
                          "--mode", "odirect" if pad else "none"))

        record(11, 10, 0)
        record(epoch, 3, carry)
        root = Path(directory)
        seg = root / "bb_seg_000002.wal"
        data = seg.read_bytes()
        # Preserve the real header. Use the writer's CRC-valid PAD slot.
        seg.write_bytes(data[:64] + (data[-64:] * 63 if pad else b""))
        record(epoch, 5, carry)
        third = (root / "bb_seg_000003.wal").read_bytes()
        assert struct.unpack_from("<QQ", third, 16) == (epoch, carry)
        result = json.loads(sp.check_output([BIN / "bb_recover", "--dir", directory], timeout=5))
        assert result["unique_telemetry_records"] == 15 and result["dup_seqs"] == 0


def wait_stop_request(path, writer):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with path.open("rb") as f:
            f.seek(32)
            if f.read(4) == b"\x01\0\0\0":
                return
        assert writer.poll() is None
        time.sleep(0.002)
    pytest.fail("writer did not request producer shutdown")


@pytest.mark.parametrize("scenario", ["delayed", "busy", "timeout"])
def test_writer_only_stop(ring, scenario):
    path, launch = ring
    with TemporaryDirectory() as directory:
        busy = scenario == "busy"
        writer = launch("writer", "--dir", directory, "--mode", "none" if busy else "odirect",
                        "--batch", "1" if busy else "64", "--exit-on-idle", "10000")
        producer = launch("producer", "--continuous", "--rate", "200000" if busy else "5000")
        wait_tail(path, 64, writer)
        if not busy:
            producer.send_signal(signal.SIGSTOP)
            _, status = os.waitpid(producer.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status)
        start = time.monotonic()
        writer.send_signal(signal.SIGINT if busy else signal.SIGTERM)
        wait_stop_request(path, writer)
        if scenario == "timeout":
            out, err = writer.communicate(timeout=5)
            assert writer.returncode == 1 and "shutdown timeout" in err
            assert 1.9 <= time.monotonic() - start < 5
            producer.send_signal(signal.SIGCONT)
            p = finish(producer)
            w = json.loads(out)
            assert w["synchronized"] == w["written"] and w["pending"] == 0
            strict(directory, w["synchronized"])
            # If paused mid-push, the last record remains available to restart.
            head, tail = counters(path)
            assert head == p["enqueued"] and tail == w["synchronized"]
            if head != tail:
                finish(launch("writer", "--dir", directory, "--exit-on-idle", "0"))
            strict(directory, head)
            return
        if not busy:
            time.sleep(0.4)
            assert writer.poll() is None
            producer.send_signal(signal.SIGCONT)
        p, w = finish(producer), finish(writer)
        assert time.monotonic() - start < 5
        n = p["enqueued"]
        assert p["dropped"] == 0 and w["synchronized"] == n
        assert counters(path) == (n, n)
        strict(directory, n)


@pytest.mark.parametrize("mode", MODES)
def test_retention_empty_restart(ring, mode):
    _, launch = ring
    with TemporaryDirectory(dir=os.getenv("BB_EXT4_DIR") if mode == "odirect" else "/dev/shm") as directory:
        args = ("writer", "--dir", directory, "--max-segments", "1", "--mode", mode,
                "--exit-on-idle", "0")
        finish(launch("producer", "--count", "10"))
        finish(launch(*args))
        root = Path(directory)
        old = root / "bb_seg_000001.wal"
        original = old.read_bytes()
        assert finish(launch(*args, "--accept-completed"))["written"] == 0
        assert old.read_bytes() == original
        strict(directory, 10)
        finish(launch("producer", "--count", "7"))
        assert finish(launch(*args))["synchronized"] == 7
        assert not old.exists() and len(list(root.glob("*.wal"))) == 1
        strict(directory, 7)


def test_numbered_discarded_evidence():
    with TemporaryDirectory(dir="/dev/shm") as directory:
        root = Path(directory)
        wal = root / "bb_seg_000001.wal"
        backup = Path(str(wal) + ".discarded")
        backup.write_bytes(b"original")
        one = Path(str(backup) + ".1")
        one.write_bytes(b"second")
        link = Path(str(backup) + ".2")
        link.symlink_to(one)
        for suffix, data in enumerate((b"tail A", b"tail B"), 3):
            wal.write_bytes(data)
            r = sp.run([BIN / "bb_recover", "--dir", directory, "--crash-tolerant",
                        "--repair"], capture_output=True, timeout=5)
            assert r.returncode == 2 and wal.read_bytes() == b""
            assert backup.read_bytes() == b"original" and one.read_bytes() == b"second"
            assert link.is_symlink()
            assert Path(str(backup) + f".{suffix}").read_bytes() == data
        assert Path(str(backup) + ".3").read_bytes() == b"tail A"


@pytest.mark.parametrize("empty", ["header", "pad", "neither"])
def test_retention_two_slots(ring, empty):
    _, launch = ring
    with TemporaryDirectory() as directory:
        root = Path(directory)

        def record(n):
            finish(launch("producer", "--count", str(n)))
            finish(launch("writer", "--dir", directory, "--mode", "odirect",
                          "--max-segments", "2", "--exit-on-idle", "0"))

        record(10)
        record(3)
        second = root / "bb_seg_000002.wal"
        data = second.read_bytes()
        if empty != "neither":
            second.write_bytes(data[:64] + (data[-64:] * 63 if empty == "pad" else b""))
        record(7)
        expected = 10 if empty == "neither" else 17
        survivor = 2 if empty == "neither" else 1
        assert sorted(p.name for p in root.glob("*.wal")) == [
            f"bb_seg_{survivor:06}.wal", "bb_seg_000003.wal"]
        r = json.loads(sp.check_output([BIN / "bb_recover", "--dir", directory], timeout=5))
        assert r["valid_records"] == r["unique_telemetry_records"] == expected


@pytest.mark.parametrize("mode", ["--strict", "--crash-tolerant"])
@pytest.mark.parametrize("damaged", [1, 2, 3])
def test_missing_prefix_in_each_epoch(ring, mode, damaged):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        for epoch in (901, 7, 902):
            finish(launch("producer", "--epoch", str(epoch), "--count", "6"))
            finish(launch("writer", "--dir", directory, "--mode", "none"))
        clean = json.loads(sp.check_output([BIN / "bb_recover", "--dir", directory,
                                            mode, "--json"], timeout=5))
        assert clean["unique_telemetry_records"] == 18 and clean["last_seq"] == 6
        assert clean["seq_gaps"] == clean["missing_events"] == 0
        path = Path(directory) / f"bb_seg_{damaged:06d}.wal"
        data = path.read_bytes()
        assert len(data) == 7 * 64
        # Remove complete records. Every remaining CRC is still valid.
        path.write_bytes(data[:64] + data[192:])
        result = sp.run([BIN / "bb_recover", "--dir", directory, mode, "--json"],
                        capture_output=True, timeout=5)
        report = json.loads(result.stdout)
        assert result.returncode == 2 and report["epochs"] == 3
        assert report["unique_telemetry_records"] == 16 and report["crc_errors"] == 0
        assert report["seq_gaps"] == 1 and report["missing_events"] == 2


@pytest.mark.parametrize("removed", [0, 2])
def test_retained_continuation_uses_header_baseline(ring, removed):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        for prev in (0, 6):
            finish(launch("producer", "--epoch", "81", "--count", "6",
                          "--continue-seq", str(prev)))
            finish(launch("writer", "--dir", directory, "--mode", "none"))
        strict(directory, 12)
        root = Path(directory)
        (root / "bb_seg_000001.wal").unlink()
        path = root / "bb_seg_000002.wal"
        data = path.read_bytes()
        path.write_bytes(data[:64] + data[64 * (1 + removed):])
        result = sp.run([BIN / "bb_recover", "--dir", directory, "--strict", "--json"],
                        capture_output=True, timeout=5)
        report = json.loads(result.stdout)
        assert result.returncode == (2 if removed else 0)
        assert report["missing_events"] == removed and report["seq_gaps"] == int(removed > 0)


def damaged_final_segment(launch, root, damage):
    """Seal 2,000 records, damage slot 100, and queue a new producer epoch."""
    finish(launch("producer", "--epoch", "111", "--count", "2000"))
    finish(launch("writer", "--dir", root, "--exit-on-idle", "0"))
    seg = root / "bb_seg_000001.wal"
    data = bytearray(seg.read_bytes())
    assert len(data) == 64 * 2001
    offset = 64 * 100
    if damage == "bit flip":
        data[offset + 30] ^= 1
    else:
        data[offset:offset + 64] = bytes(64)
    seg.write_bytes(data)
    report = sp.run([BIN / "bb_recover", "--dir", root, "--strict"], capture_output=True, timeout=5)
    assert report.returncode == 3
    assert json.loads(report.stdout)["valid_after_discard"] == 1900
    finish(launch("producer", "--epoch", "222", "--count", "500"))
    return seg, bytes(data), offset


def restart_writer(launch, root, *flags):
    writer = launch("writer", "--dir", root, "--exit-on-idle", "0", *flags)
    out, err = writer.communicate(timeout=8)
    return writer.returncode, out, err


def check_repaired(root, seg, data, offset, result):
    rc, out, err = result
    assert rc == 0 and json.loads(out)["committed"] == 500
    backup = Path(str(seg) + ".discarded")
    lines = err.splitlines()
    assert len(lines) == 1 and str(backup) in lines[0]
    assert "discarded_records=1901 " in lines[0]
    assert f"discarded_tail_bytes={len(data) - offset} " in lines[0]
    assert seg.read_bytes() == data[:offset] and backup.read_bytes() == data[offset:]


def test_startup_refuses_to_discard_valid_records(ring):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        root = Path(directory)
        _, _, offset = damaged_final_segment(launch, root, "bit flip")
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        rc, _, err = restart_writer(launch, root)
        assert rc == 3
        assert "bb_seg_000001.wal" in err and f"offset {offset} " in err and "1900 valid records" in err
        assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_accept_discard_repairs_and_reports(ring):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        root = Path(directory)
        damaged = damaged_final_segment(launch, root, "bit flip")
        check_repaired(root, *damaged, restart_writer(launch, root, "--accept-discard"))


def test_zero_hole_still_repairs_at_startup(ring):
    _, launch = ring
    with TemporaryDirectory(dir="/dev/shm") as directory:
        root = Path(directory)
        damaged = damaged_final_segment(launch, root, "zero hole")
        check_repaired(root, *damaged, restart_writer(launch, root))


@pytest.mark.parametrize("mode", ["fdatasync-batch", "odirect"])
def test_same_epoch_producer_restart(ring, mode):
    path, launch = ring
    with TemporaryDirectory(dir=os.getenv("BB_EXT4_DIR") if mode == "odirect" else "/dev/shm") as directory:
        writer = launch("writer", "--dir", directory, "--mode", mode, "--exit-on-idle", "3000")
        first = launch("producer", "--epoch", "7", "--continuous", "--rate", "1000")
        time.sleep(1)
        first.kill()
        assert first.wait(timeout=5) == -signal.SIGKILL
        a = counters(path)[0]
        assert 0 < a < 2000
        second = finish(launch("producer", "--epoch", "7", "--continue-seq", "2000",
                               "--count", "500", "--rate", "1000"))
        assert second["enqueued"] == 500 and second["dropped"] == 0
        out, err = writer.communicate(timeout=10)
        assert writer.returncode == 0, err
        assert json.loads(out)["committed"] == a + 500
        assert len(err.splitlines()) == 1 and "switching ring: epoch 7 -> 7, instance " in err
        result = sp.run([BIN / "bb_recover", "--dir", directory, "--strict"],
                        capture_output=True, timeout=5)
        r = json.loads(result.stdout)
        assert result.returncode == 2 and r["epochs"] == 1
        assert r["unique_telemetry_records"] == a + 500 and r["dup_seqs"] == 0
        assert r["seq_gaps"] == 1 and r["missing_events"] == 2000 - a
