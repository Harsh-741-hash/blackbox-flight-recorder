"""F6: Linux block-layer sync discipline, not a physical power-cut model.

No externally supplied device, mountpoint or image paths. Format a new regular
file before attaching it. Only the generated dm mapping is mounted.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time
import uuid

from fault_inject import (RAM, SEED, Trial, check, counters, inspect, interrupt,
                          source_slots, stop_process, verify_prefix)

F6_MODES = ("none", "batch100", "odirect", "naive")
SIZE = 64 * 1024 * 1024


def oracle_value(raw):
    lines = raw.splitlines(keepends=True)
    check(lines, "empty oracle")
    previous = 0
    for line in lines:
        match = re.fullmatch(rb"synced_seq=(\d+)\n", line)
        check(match is not None, "oracle truncated or malformed")
        current = int(match[1])
        check(previous < current <= 65536, "invalid oracle progression")
        previous = current
    return previous


def hosted(env):
    return (env.get("GITHUB_ACTIONS") == "true" and env.get("BB_HOST") == "github-hosted"
            and env.get("GITHUB_EVENT_NAME") == "push" and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("BB_F6_PROBE") == "passed")


def execute(t, *args, privileged=True):
    cmd = (["sudo", "-n"] if privileged else []) + list(map(str, args))
    try:
        r = sp.run(cmd, capture_output=True, text=True, timeout=20)
    except sp.TimeoutExpired:
        t.data["processes"].append(dict(argv=cmd, timed_out=True))
        raise
    t.data["processes"].append(dict(argv=cmd, rc=r.returncode, stdout=r.stdout, stderr=r.stderr))
    check(r.returncode == 0, f"command failed {cmd}: {r.stderr}")
    return r.stdout.strip()


class Mapping:
    def __init__(self, t):
        self.t = t
        self.name = "bb4_" + uuid.uuid4().hex
        self.dev = Path("/dev/mapper") / self.name
        self.mount = t.root / "mnt"
        self.image = t.root / "loop.img"
        self.loop = None
        self.created = self.suspended = False

    def dm(self, action, *args):
        return execute(self.t, "dmsetup", action, self.name, *args)

    def attach(self):
        self.mount.mkdir()
        with self.image.open("xb") as stream:
            stream.truncate(SIZE)
        execute(self.t, "mkfs.ext4", "-q", "-E", "lazy_itable_init=0,lazy_journal_init=0",
                self.image, privileged=False)
        loop = execute(self.t, "losetup", "--find", "--show", self.image)
        check(re.fullmatch(r"/dev/loop\d+", loop), "unexpected loop device")
        self.loop = loop
        check(execute(self.t, "losetup", "--list", "--noheadings", "--output", "BACK-FILE", loop) == str(self.image),
              "backing file mismatch")
        self.dm("create", "--table", f"0 {SIZE//512} flakey {loop} 0 3600 1")
        self.created = True
        self.mount_fs()
        work = self.mount / "wal"
        execute(self.t, "install", "-d", "-m", "0700", "-o", os.getuid(), "-g", os.getgid(), work)
        # Commit only fixture preparation, before any telemetry is generated.
        execute(self.t, "sync", "-f", work, privileged=False)
        self.t.directory = work
        check(work.stat().st_dev != self.t.root.stat().st_dev, "oracle must be on another filesystem")

    def mount_fs(self):
        execute(self.t, "mount", "-t", "ext4", "-o", "nosuid,nodev,noexec", self.dev, self.mount)
        check(self.mount.is_mount() and self.mount.stat().st_dev == self.dev.stat().st_rdev,
              "wrong mount identity")

    def reload(self, drop):
        table = (f"flakey {self.loop} 0 0 3600 1 drop_writes" if drop
                 else f"linear {self.loop} 0")
        self.dm("load", "--table", f"0 {SIZE//512} {table}")
        # A normal filesystem freeze would flush precisely the dirty data
        # whose loss in the unsynced control is being measured.
        opts = ("--noflush", "--nolockfs") if drop else ()
        self.suspended = True
        self.dm("suspend", *opts)
        self.dm("resume", *opts)
        self.suspended = False
        actual = self.dm("table")
        check(("drop_writes" in actual) if drop else ("linear" in actual), "wrong active target")

    def detach(self):
        if self.suspended:
            self.dm("resume", "--noflush", "--nolockfs")
        if self.mount.is_mount():
            check(self.created and self.mount.stat().st_dev == self.dev.stat().st_rdev,
                  "refusing to unmount an unrelated device")
            execute(self.t, "umount", self.mount)
        if self.created:
            self.dm("remove", "--retry")
        if self.loop:
            check(execute(self.t, "losetup", "--list", "--noheadings", "--output", "BACK-FILE", self.loop) == str(self.image),
                  "refusing to detach an unrelated loop device")
            execute(self.t, "losetup", "-d", self.loop)


@contextmanager
def defer_interrupts():
    received = []
    def remember(signum, frame):
        received.append(signum)
    original = {sig: signal.signal(sig, remember)
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in original.items():
            signal.signal(sig, handler)
    if received:
        interrupt(received[0], None)


@contextmanager
def disposable(t):
    m = Mapping(t)
    complete = False
    try:
        # Defer ordinary cancellation only while acquiring named resources
        # so cleanup knows exactly which loop and mapping belong to us.
        with defer_interrupts():
            m.attach()
        yield m
        complete = True
    finally:
        with defer_interrupts():
            try:
                t.cleanup()
            finally:
                m.detach()
        if complete:
            m.image.unlink()


def validate_recovery(t, oracle, source):
    naive = t.mode == "naive"
    if not naive:
        report = t.recover("--crash-tolerant", codes=(0, 2))
        t.recover("--crash-tolerant", "--repair", codes=(0, 2))
        strict = t.recover(codes=(0, 2))
        t.data.update(strict=strict["exit_code"], discarded=report["discarded_tail_bytes"])
    files = list(t.directory.glob("*.wal"))
    if not naive and len(files) == 1 and not files[0].stat().st_size:
        seqs, metrics = [], dict(valid=0, unique=0, duplicates=0, bad_records=0, torn_bytes=0, pad=0)
    else:
        seqs, metrics = inspect(t.directory, naive, source)
    present = set(seqs)
    lost = sum(i not in present for i in range(1, oracle+1))
    t.data.update(metrics, lost_pre_drop=lost)
    if not naive:
        check(strict["unique_telemetry_records"] == len(present) and
              strict["valid_records"] == len(seqs) and not metrics["duplicates"],
              "independent recovery disagrees")
        if t.mode in ("batch100", "odirect"):
            verify_prefix(seqs, oracle)
        check(seqs == list(range(1, len(seqs)+1)), "non-prefix recovery")
    return lost


def experiment(t):
    with disposable(t) as mapping:
        oracle_file = t.root / "oracle.log"
        writer = t.writer(oracle=oracle_file)
        start = time.monotonic()
        producer = t.producer(None, 10000, 4)
        t.ready(writer)
        # Reserve 150 ms of the allowed window for the actual table switch.
        target = t.rng.uniform(.5, 2.35)
        time.sleep(max(0, start + target - time.monotonic()))
        # Freeze the sole sidecar appender. The snapshot cannot include any
        # acknowledgement after activation, even if reload takes time.
        stop_process(writer)
        oracle = oracle_value(oracle_file.read_bytes())
        check(oracle <= counters(t.ring)[0], "oracle ahead of producer")
        t.data.update(target_s=target, oracle=oracle, stopped_s=time.monotonic()-start)
        mapping.reload(True)
        t.data["drop_s"] = time.monotonic() - start
        check(.5 <= t.data["drop_s"] <= 2.5, "activation outside planned drop window")
        writer.send_signal(signal.SIGCONT)
        time.sleep(max(.25, start + 3 - time.monotonic()))
        check(writer.poll() is None and producer.poll() is None, "premature exit")
        t.kill(writer)
        t.kill(producer)
        post = oracle_value(oracle_file.read_bytes())
        check(post > oracle, "no evidence of acknowledged writes during drop interval")
        t.data["post_drop_ack"] = post
        check(post <= counters(t.ring)[0], "post-drop oracle ahead of producer")
        source = source_slots(t.ring)
        check(counters(t.ring)[2] == 0, "F6 ring overflow")
        execute(t, "umount", mapping.mount)
        mapping.reload(False)
        mapping.mount_fs()
        check(t.directory.is_dir(), "fixture directory vanished")
        validate_recovery(t, oracle, source)
        check(post > t.data["unique"], "drop interval had no observable loss")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="nonprivileged configuration check only")
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    jobs = [(m, i) for m in F6_MODES for i in range(10)]
    if args.check:
        check(len(set(jobs)) == 40 and oracle_value(b"synced_seq=1\n") == 1, "bad configuration")
        print("F6 configuration only: 40 planned trials, 0 executed")
        return
    check(hosted(os.environ) and os.geteuid() != 0 and sys.platform == "linux",
          "F6 requires the probed GitHub-hosted main push job")
    for cmd in ("sudo", "dmsetup", "losetup", "mkfs.ext4", "mount", "umount", "install", "sync"):
        check(shutil.which(cmd), f"missing {cmd}")
    check(sp.check_output(["findmnt", "-no", "FSTYPE", "-T", RAM], timeout=5).strip() == b"tmpfs",
          "require tmpfs")
    check(shutil.disk_usage(RAM).free >= SIZE + 16*1024*1024, "insufficient CI tmpfs space")
    root = Path(tempfile.mkdtemp(dir=RAM, prefix="bb-f6-"))
    print(f"F6 evidence: {root}", flush=True)
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    control_losses = 0
    for mode, index in jobs:
        path = root / f"{mode}-{index}"
        path.mkdir()
        trial = Trial(path, "F6", args.seed, index, mode)
        try:
            experiment(trial)
            if mode == "none":
                control_losses += trial.data["lost_pre_drop"]
        except BaseException as exc:
            trial.data["error"] = repr(exc)
            raise
        finally:
            (path / "trial.json").write_text(json.dumps(trial.data, indent=2))
            print(json.dumps(trial.data), flush=True)
    check(control_losses > 0, "inconclusive: none showed no pre-drop loss across ten trials")
    print("PASS: 40 F6 trials, synchronized prefixes preserved and control loss observed")


if __name__ == "__main__":
    main()
