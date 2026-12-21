#!/usr/bin/env python3
"""Phase 4 unprivileged trials. Run from the repository after make.

Only private tmpfs workloads are supported here. Use f6_dm_flakey.sh for
the separate hosted-runner experiment. See --help for reproducible subsets.
"""
import argparse
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import struct
import subprocess as sp
import tempfile
import time
import uuid

BIN = Path(__file__).resolve().parents[1] / "build"
RAM = Path("/dev/shm")
MODES = {"none": 0, "batch100": 100, "batch10": 10, "odirect": 10, "naive": 0}
CASES = {"F1": 20, "F2": 50, "F3": 50, "F3b": 20, "F4": 5, "F5": 5}
SMOKE = dict(F1=1, F2=6, F3=3, F3b=1, F4=1, F5=1)
SEED = 41004


class Failure(RuntimeError):
    pass


def check(ok, reason):
    if not ok:
        raise Failure(reason)


def crc_table():
    for i in range(256):
        for _ in range(8):
            i = (i >> 1) ^ (0x82F63B78 if i & 1 else 0)
        yield i


TABLE = tuple(crc_table())


def crc32c(data):
    v = 0xffffffff
    for b in data:
        v = (v >> 8) ^ TABLE[(v ^ b) & 255]
    return v ^ 0xffffffff


def valid(slot):
    return len(slot) == 64 and crc32c(slot[:60]) == int.from_bytes(slot[60:], "little")


def counters(path):
    with path.open("rb") as stream:
        data = stream.read(200)
    check(len(data) == 200, "short SHM header")
    return tuple(struct.unpack_from("<Q", data, off)[0] for off in (64, 128, 192))


def stop_process(child):
    child.send_signal(signal.SIGSTOP)
    until = time.monotonic() + 3
    while time.monotonic() < until:
        pid, status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
        if pid:
            if not os.WIFSTOPPED(status):
                child.returncode = os.waitstatus_to_exitcode(status)
                raise Failure(f"child exited before SIGSTOP: {child.returncode}")
            return
        time.sleep(.001)
    raise Failure("SIGSTOP timeout")


def source_slots(path):
    head, _, _ = counters(path)
    check(0 < head <= 65536, f"source overwritten or empty: {head}")
    with path.open("rb") as stream:
        stream.seek(256)
        data = stream.read(head * 64)
    check(len(data) == head * 64, "truncated source")
    return data


def inspect(directory, naive=False, source=None):
    """Independent framing, CRC and payload checks. Raw naive failures are metrics."""
    seqs = []
    bad = torn = pad = 0
    for path in sorted(directory.glob("bb_seg_*.wal")):
        data = path.read_bytes()
        if not naive:
            h = data[:64]
            check(valid(h) and h[:8] == b"BBWAL001" and
                  struct.unpack_from("<II", h, 8) == (1, int(path.stem[7:])),
                  f"invalid header: {path.name}")
            data = data[64:]
        torn += len(data) % 64
        for i in range(0, len(data) - 63, 64):
            slot = data[i:i + 64]
            magic, kind, _, seq = struct.unpack_from("<IHHQ", slot)
            good = magic == 0x42425231 and valid(slot)
            if not naive and kind == 5 and seq == 0 and good:
                pad += 1
                continue
            good = good and 1 <= kind <= 4 and seq > 0
            if source is not None:
                good = good and source[(seq - 1) * 64:seq * 64] == slot
            if not good:
                bad += 1
            else:
                seqs.append(seq)
    check(naive or not (bad or torn), f"bad={bad} torn_bytes={torn}")
    return seqs, dict(valid=len(seqs), unique=len(set(seqs)), duplicates=len(seqs)-len(set(seqs)),
                      bad_records=bad, torn_bytes=torn, pad=pad)


def verify_prefix(seqs, acknowledged):
    check(acknowledged > 0, "missing pre-fault oracle")
    check(len(seqs) >= acknowledged and
          all(seq == i for i, seq in enumerate(seqs[:acknowledged], 1)),
          f"incomplete or reordered acknowledged prefix through {acknowledged}")


def verify_replay(seqs, tail, count):
    # One crash permits one overlap: the first writer may have written
    # beyond the published tail, and restart must begin at tail + 1.
    overlap = len(seqs) - count
    check(0 <= overlap <= count-tail, "unexpected replay length")
    check(seqs == list(range(1, tail+overlap+1)) + list(range(tail+1, count+1)),
          "lost, reordered, or unrelated replay records")


def overload(p, r, head, tail, dropped):
    check(head == tail == p["enqueued"] == r["unique_telemetry_records"] == r["valid_records"],
          "delivery mismatch")
    check(p["last_offered_seq"] == p["offered"] == head + dropped and
          dropped == p["dropped"] > 0, "incorrect producer drop accounting")
    check(not any(r[k] for k in ("dup_seqs", "crc_errors", "zero_holes", "truncated_bytes",
                                 "zero_tail_bytes", "discarded_segments", "discarded_tail_bytes")),
          "unrelated recovery warning")
    check(r["exit_code"] == (2 if r["seq_gaps"] else 0) and
          bool(r["seq_gaps"]) == bool(r["missing_events"]), "incorrect gap classification")
    check(r["last_seq"] <= p["offered"] and
          r["missing_events"] + p["offered"] - r["last_seq"] == dropped, "missing count mismatch")


class Trial:
    def __init__(self, root, name, seed, index, mode):
        self.root = root
        self.directory = root / "wal"
        self.ring = RAM / ("bb4_" + uuid.uuid4().hex)
        self.children = {}
        self.mode = mode
        self.index = index
        self.data = dict(case=name, mode=mode, seed=seed, trial=index, processes=[])
        self.rng = random.Random(f"{seed}/{name}/{index}/{mode}")

    def start(self, *args, role="", prefix=()):
        cmd = [*prefix, BIN / ("bb_" + role), *args]
        if role != "recover":
            cmd += ["--name", "/" + self.ring.name]
        proc = sp.Popen(list(map(str, cmd)), stdout=sp.PIPE, stderr=sp.PIPE,
                        text=True, start_new_session=True)
        self.children[proc] = role
        return proc

    def finish(self, proc, codes=(0,), timeout=20):
        try:
            out, err = proc.communicate(timeout=timeout)
        except sp.TimeoutExpired:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate(timeout=4)
            self.children.pop(proc)
            self.data["processes"].append(dict(argv=proc.args, rc=proc.returncode,
                                               stdout=out, stderr=err, timed_out=True))
            raise Failure(f"timeout: {proc.args}")
        self.children.pop(proc)
        self.data["processes"].append(dict(argv=proc.args, rc=proc.returncode, stdout=out, stderr=err))
        check(proc.returncode in codes, f"{proc.args} returned {proc.returncode}: {err} {out}")
        if proc.returncode < 0:
            return None
        result = json.loads(out)
        check(result.get("exit_code", result.get("rc", 0)) == proc.returncode, "JSON/exit mismatch")
        return result

    def kill(self, proc):
        check(proc.poll() is None, "target exited before SIGKILL")
        os.killpg(proc.pid, signal.SIGKILL)
        self.finish(proc, (-signal.SIGKILL,), timeout=4)

    def cleanup(self):
        for child in list(self.children):
            try:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                self.finish(child, (-signal.SIGKILL,), timeout=4)
            except (Failure, ProcessLookupError, sp.TimeoutExpired):
                child.kill()
                child.wait(timeout=4)
        self.ring.unlink(missing_ok=True)

    def producer(self, count, rate, duration=None):
        limit = ["--duration", duration] if duration else ["--count", count]
        return self.start("--rate", rate, *limit, role="producer")

    def writer(self, *args, prefix=(), oracle=None):
        naive = self.mode == "naive"
        mode = "fdatasync-batch" if self.mode.startswith("batch") else self.mode
        opts = [] if naive else ["--mode", mode, "--sync-ms", MODES[self.mode] or 100]
        if oracle:
            opts += ["--oracle", oracle]
        return self.start("--dir", self.directory, "--exit-on-idle", 0, "--wait-ring", 10000,
                          *opts, *args, role="naive_writer" if naive else "writer", prefix=prefix)

    def recover(self, *flags, codes=(0,)):
        return self.finish(self.start("--dir", self.directory, *flags, role="recover"), codes)

    def ready(self, writer, minimum=1):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            check(writer.poll() is None, "writer exited prematurely")
            if self.ring.exists() and self.ring.stat().st_size >= 200 and counters(self.ring)[1] >= minimum:
                return
            time.sleep(.002)
        raise Failure("no writer progress")

    def replay(self, smoke):
        count = 6000 if smoke else 50000
        writer = self.writer()
        producer = self.producer(count, 10000)
        self.ready(writer, 128)
        delay = self.rng.uniform(.04, .25) if smoke else self.rng.uniform(.1, 4.4)
        self.data["kill_delay"] = delay
        time.sleep(delay)
        check(producer.poll() is None and writer.poll() is None, "missed crash window")
        self.kill(writer)
        h, t, _ = counters(self.ring)
        self.data.update(head_at_kill=h, tail_at_kill=t)
        check(0 < t <= h < count, "invalid kill point")
        naive = self.mode == "naive"
        if naive:
            _, self.data["before_restart"] = inspect(self.directory, True, source_slots(self.ring))
        else:
            self.recover("--crash-tolerant", codes=(0, 2))
            self.recover("--crash-tolerant", "--repair", codes=(0, 2))
            self.recover(codes=(0, 2))
        second = self.writer()
        p = self.finish(producer)
        self.finish(second)
        check(counters(self.ring) == (count, count, 0) and p["enqueued"] == count,
              "producer or tail mismatch")
        seqs, metrics = inspect(self.directory, naive, source_slots(self.ring))
        self.data.update(metrics, lost=count - metrics["unique"])
        if naive:
            self.data["restart_policy"] = "raw writer opens next exclusive segment (no overwrite, no durability)"
        else:
            r = self.recover(codes=(0, 2))
            verify_replay(seqs, t, count)
            self.data["strict"] = r["exit_code"]
            check(r["unique_telemetry_records"] == count and r["dup_seqs"] == metrics["duplicates"]
                  and not r["seq_gaps"] and r["exit_code"] == (2 if metrics["duplicates"] else 0),
                  "unexplained recovery result")

    def damage(self, case):
        p = self.finish(self.producer(1200, 100000))
        check(p["enqueued"] == 1200, "incomplete fixture")
        self.finish(self.writer("--seg-bytes", 65536))
        self.recover()
        sealed, last = sorted(self.directory.glob("*.wal"))
        if case == "F2":
            variant = self.index % 6
            original = last.read_bytes()
            n = {0: 1, 5: 63, 6: 63}.get(self.index, self.rng.randint(1, 63))
            damaged = [original[:-n], original + bytes(128+n), b"", original[:64],
                       original[:n], original + original[64:64+n]][variant]
            last.write_bytes(damaged)
            self.data.update(variant=variant, length=len(damaged))
            report = self.recover("--repair", codes=(2,))
            if variant == 1:
                check(report["zero_tail_bytes"] == 128+n, "zero tail bytes")
            expected = [1199, 1200, 1023, 1023, 1023, 1200][variant]
            check(last.stat().st_size == (0 if variant in (2, 4) else (expected-1023+1)*64),
                  "incorrect repair boundary")
            snapshot = {x.name: x.read_bytes() for x in self.directory.iterdir()}
            self.recover("--repair", codes=(0, 2))
            check(snapshot == {x.name: x.read_bytes() for x in self.directory.iterdir()},
                  "non-idempotent repair")
            r = self.recover(codes=(2,) if variant in (2, 3, 4) else (0,))
            seqs, _ = inspect(self.directory, source=source_slots(self.ring)) if last.stat().st_size else ([], {})
            check(r["valid_records"] == expected and
                  (seqs == list(range(1, expected+1)) if last.stat().st_size else
                   sealed.read_bytes()[64:] == source_slots(self.ring)[:1023*64]), "wrong recovered prefix")
            # Repeat on a fresh copy with tolerant repair, checking the entire
            # discarded suffix, including partial headers and zero bytes.
            repaired = last.read_bytes()
            last.write_bytes(damaged)
            self.recover("--crash-tolerant", "--repair", codes=(2,))
            check(last.read_bytes() == repaired, "repair modes disagree on retained bytes")
            suffix = damaged[len(repaired):]
            if suffix:
                check(Path(str(last)+".discarded").read_bytes() == suffix, "backup mismatch")
            self.recover(codes=(r["exit_code"],))
            self.data.update(valid=expected, strict=r["exit_code"], discarded=len(suffix))
            return
        data = bytearray(sealed.read_bytes())
        offset = 0 if case == "F3b" else 64*self.rng.randint(2, 1022)
        variant = 0 if case == "F3b" else self.index % 3
        flips = []
        if variant == 2:
            data[offset:offset+64] = bytes(64)
        else:
            for pos in self.rng.sample(range(64), 1 if variant == 0 else 4):
                mask = 1 << self.rng.randrange(8)
                data[offset+pos] ^= mask
                flips.append((offset+pos, mask))
        sealed.write_bytes(data)
        self.data.update(offset=offset, variant=variant, flips=flips)
        for flags in [(), ("--crash-tolerant", "--repair")]:
            r = self.recover(*flags, codes=(3,))
            check(r["zero_holes" if variant == 2 else "crc_errors"] > 0, "damage missed")
        check(sealed.read_bytes() == data, "modified sealed evidence")
        self.data.update(strict=3, silent_corruptions=0)

    def rotate(self, smoke):
        segments, cap = (4, 2) if smoke else (20, 16)
        slots = 1048576 // 64 - 1
        count = slots * segments
        trace = self.root / "rotation.trace"
        prefix = ["strace", "-qq", "-yy", "-s", "1024",
                  "-e", "trace=openat,write,pwrite64,unlink,unlinkat,fdatasync,fsync", "-o", trace]
        writer = self.writer("--seg-bytes", 1048576, "--max-segments", cap, prefix=prefix)
        p = self.finish(self.producer(count, 50000))
        self.finish(writer)
        check(p["dropped"] == 0 and p["enqueued"] == count, "rotation workload dropped records")
        validate_trace(trace.read_text(), self.directory, segments, cap, min_bytes=slots * 64 + 64)
        paths = sorted(self.directory.glob("*.wal"))
        check([x.name for x in paths] == [f"bb_seg_{i:06}.wal" for i in range(segments-cap+1, segments+1)]
              and all(x.stat().st_size == 1048576 for x in paths), "retention mismatch")
        r = self.recover()
        seqs, metrics = inspect(self.directory)
        check(seqs == list(range(count-cap*slots+1, count+1)) and r["valid_records"] == cap*slots,
              "retained sequence mismatch")
        self.data.update(metrics, strict=0, sealed=segments, evictions=segments-cap, sync_order=True)

    def burst(self):
        writer = self.writer()
        stop_process(writer)
        p = self.finish(self.producer(None, 200000, 2))
        check(p["offered"] <= 400000, "producer crossed the duration deadline")
        check(counters(self.ring)[1] == 0, "writer ran during burst")
        writer.send_signal(signal.SIGCONT)
        self.finish(writer)
        r = self.recover(codes=(0, 2))
        overload(p, r, *counters(self.ring))
        seqs, metrics = inspect(self.directory, source=source_slots(self.ring))
        check(seqs == list(range(1, p["enqueued"]+1)), "fully stopped trial was not a prefix")
        self.data.update(metrics, strict=r["exit_code"], offered=p["offered"], dropped=p["dropped"],
                         head=counters(self.ring)[0], tail=counters(self.ring)[1],
                         visible_missing=r["missing_events"])


def validate_trace(text, directory, segments, cap, min_bytes=4097):
    """Check successful kernel returns and ordering, with -yy descriptor paths:
    openat(seg, O_CREAT) -> fsync(dir) -> write/pwrite64 (>= min_bytes) -> fdatasync(seg)
    -> (if seg > cap) unlink(seg-cap) -> fsync(dir).

    Rejects premature unlink before replacement telemetry write + fdatasync, even if
    the same victim path appears multiple times in the trace.

    Limitation: strace syscall byte counts alone cannot prove payload bytes are
    non-PAD telemetry without full payload capture (prohibitive overhead on Pi).
    rotate() therefore pairs this ordering check with post-run segment sizes,
    STRICT recovery, and exact sequence continuity verification."""
    lines = text.splitlines()
    cursor = 0
    unlinked_at = {}

    for idx, line in enumerate(lines):
        if line.startswith(("unlink(", "unlinkat(")) and re.search(r" = [0-9]+", line):
            m = re.search(r'"([^"]*bb_seg_\d+\.wal)"', line)
            if m:
                unlinked_at.setdefault(m.group(1), []).append(idx)

    def expect(call, path, marker=""):
        nonlocal cursor
        for index in range(cursor, len(lines)):
            line = lines[index]
            names = ("unlink(", "unlinkat(") if call == "unlink" else (call + "(",)
            if not line.startswith(names) or marker not in line:
                continue
            if f'"{path}"' not in line and f"<{path}>" not in line:
                continue
            check(bool(re.search(r" = [0-9]+(?:<[^>]+>)?$", line)), f"failed syscall {line}")
            cursor = index + 1
            return index
        raise Failure(f"missing/out-of-order {call} {path} after line {cursor}")

    def expect_telemetry_writes_before_sync(path):
        nonlocal cursor
        bytes_written = 0
        saw_data_write = False
        for index in range(cursor, len(lines)):
            line = lines[index]
            if line.startswith(("write(", "pwrite64(")) and f"<{path}>" in line:
                m = re.search(r" = (-?[0-9]+)(?: |$)", line)
                check(m is not None and int(m.group(1)) > 0, f"failed write syscall {line}")
                n = int(m.group(1))
                bytes_written += n
                if bytes_written >= min_bytes:
                    saw_data_write = True
                continue
            if line.startswith("fdatasync(") and f"<{path}>" in line:
                check(bool(re.search(r" = 0(?:<[^>]+>)?$", line)), f"failed syscall {line}")
                check(saw_data_write,
                      f"fdatasync without genuine telemetry (>={min_bytes} B) on {path} (wrote={bytes_written} B)")
                cursor = index + 1
                return index
        raise Failure(f"missing/out-of-order telemetry write + fdatasync {path} after line {cursor}")

    for seg in range(1, segments + 1):
        path = directory / f"bb_seg_{seg:06}.wal"
        expect("openat", path, "O_CREAT")
        expect("fsync", directory)
        sync_idx = expect_telemetry_writes_before_sync(path)
        if seg > cap:
            victim = str(directory / f"bb_seg_{seg-cap:06}.wal")
            for u_idx in unlinked_at.get(victim, []):
                check(u_idx > sync_idx,
                      f"premature unlink of {victim} at line {u_idx} before fdatasync at {sync_idx}")
            expect("unlink", directory / f"bb_seg_{seg-cap:06}.wal")
            expect("fsync", directory)


def schedule(smoke, chosen=None, trial=None, select_mode=None):
    for case, reps in (SMOKE if smoke else CASES).items():
        if chosen and chosen != case:
            continue
        for mode in (MODES if case == "F1" else ["none"]):
            if select_mode and select_mode != mode:
                continue
            for index in range(reps):
                if trial is None or index == trial:
                    yield case, mode, index


def trial_run(root, case, mode, index, seed, smoke, data_root=None):
    path = root / f"{case}-{mode}-{index}"
    path.mkdir()
    t = Trial(path, case, seed, index, mode)
    t.data["smoke"] = smoke
    if case in ("F2", "F3", "F3b"):
        t.directory = Path(tempfile.mkdtemp(prefix="bb4-fixture-", dir=RAM))
    elif data_root is not None:
        t.directory = Path(tempfile.mkdtemp(prefix=f"bb4-{case}-", dir=data_root))
    t.data["storage"] = "tmpfs" if (case in ("F2", "F3", "F3b") or data_root is None) else "card_ext4"
    try:
        if case == "F1":
            t.replay(smoke)
        elif case in ("F2", "F3", "F3b"):
            t.damage(case)
        elif case == "F4":
            t.rotate(smoke)
        elif case == "F5":
            t.burst()
        else:
            raise Failure("unknown case")
    except BaseException as exc:
        t.data["error"] = repr(exc)
        raise
    finally:
        try:
            t.cleanup()
        finally:
            (path / "trial.json").write_text(json.dumps(t.data, indent=2))
            if "error" in t.data and t.directory.parent == RAM:
                shutil.move(str(t.directory), str(path / "failed-fixture"))
    shutil.rmtree(t.directory)  # keep the trial log and any syscall trace
    return t.data


def interrupt(signum, _frame):
    raise InterruptedError(f"signal {signum}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--trial", type=int, help="zero-based trial index")
    parser.add_argument("--full", action="store_true", help="planned repetition counts on tmpfs")
    parser.add_argument("--data-dir", type=Path, help="optional directory for card-backed F1/F4/F5 WAL fixtures (F2/F3/F3b stay in /dev/shm)")
    args = parser.parse_args()
    jobs = list(schedule(not args.full, args.case, args.trial, args.mode))
    check(jobs, "empty selection")
    check(sp.check_output(["findmnt", "-no", "FSTYPE", "-T", RAM], timeout=5).strip() == b"tmpfs",
          "require tmpfs for unprivileged chaos runs")
    for binary in ("bb_writer", "bb_naive_writer", "bb_recover", "bb_producer"):
        check(os.access(BIN / binary, os.X_OK), f"build required: {binary}")
    if any(job[0] == "F4" for job in jobs):
        check(shutil.which("strace"), "F4 requires strace")
    # Preserve trial logs across SSH logout on systems that clear user IPC.
    dest = Path("/tmp")
    if (sp.check_output(["findmnt", "-no", "FSTYPE", "-T", dest], timeout=5).strip() != b"tmpfs"
            or not os.access(dest, os.W_OK)):
        dest = RAM
    root = Path(tempfile.mkdtemp(prefix="bb4-", dir=dest))
    print(f"Evidence: {root}", flush=True)
    print(f"Seed: {args.seed}; planned trials: {len(jobs)}", flush=True)
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    if args.data_dir is not None:
        args.data_dir.mkdir(parents=True, exist_ok=True)
    for case, mode, index in jobs:
        result = trial_run(root, case, mode, index, args.seed, not args.full, data_root=args.data_dir)
        print(json.dumps({k: v for k, v in result.items() if k != "processes"}), flush=True)
    print(f"PASS: {len(jobs)} F1-F5 trials; F6 requires isolated CI")


if __name__ == "__main__":
    main()
