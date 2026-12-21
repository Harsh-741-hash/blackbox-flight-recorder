#!/usr/bin/env python3
"""Generate small, deterministic corpus seeds for fuzz/fuzz_recover.c.

Uses the compiled bb_producer and bb_writer binaries in a temporary RAM-backed
directory (no microSD writes). Each seed is prefixed with the 1-byte control
header expected by fuzz/fuzz_recover.c:
  bits [1:0] = segment_count - 1 (0..3 -> 1..4 segments)
  bit  [2]   = 0 STRICT, 1 CRASH_TOLERANT
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile

CRC32C_POLY = 0x82F63B78
REC_SIZE = 64
REC_MAGIC = 0x42425231
EVT_PAD = 5


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ CRC32C_POLY if (crc & 1) else (crc >> 1)
    return crc ^ 0xFFFFFFFF


def make_pad_record() -> bytes:
    body = struct.pack("<IHHQQ", REC_MAGIC, EVT_PAD, 0, 0, 0) + b"\x00" * 36
    assert len(body) == 60
    return body + struct.pack("<I", crc32c(body))


def run_writer_pair(
    build_dir: pathlib.Path,
    wal_dir: pathlib.Path,
    shm_name: str,
    count: int,
    epoch: int,
    seg_bytes: int = 4096,
    mode: str = "fdatasync-batch",
) -> None:
    prod = [
        str(build_dir / "bb_producer"),
        "--name", shm_name,
        "--rate", "10000",
        "--count", str(count),
        "--epoch", str(epoch),
    ]
    writ = [
        str(build_dir / "bb_writer"),
        "--dir", str(wal_dir),
        "--name", shm_name,
        "--mode", mode,
        "--seg-bytes", str(seg_bytes),
        "--max-segments", "0",
        "--sync-ms", "50",
        "--wait-ring", "5000",
        "--accept-completed",
    ]
    p_prod = subprocess.Popen(prod, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p_writ = subprocess.Popen(writ, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out_p, err_p = p_prod.communicate(timeout=15)
        out_w, err_w = p_writ.communicate(timeout=15)
    finally:
        for p in (p_prod, p_writ):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
        shm_path = pathlib.Path("/dev/shm") / shm_name.lstrip("/")
        if shm_path.exists():
            shm_path.unlink(missing_ok=True)
    if p_prod.returncode != 0 or p_writ.returncode != 0:
        raise RuntimeError(
            f"producer rc={p_prod.returncode} err={err_p.decode(errors='replace')}; "
            f"writer rc={p_writ.returncode} err={err_w.decode(errors='replace')}"
        )


def write_seed(out_dir: pathlib.Path, name: str, ctrl: int, payload: bytes) -> None:
    p = out_dir / name
    p.write_bytes(bytes([ctrl & 0xFF]) + payload)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-dir", type=pathlib.Path, default=pathlib.Path("build"))
    ap.add_argument("--out-dir", type=pathlib.Path, default=pathlib.Path("fuzz/corpus"))
    ap.add_argument("--tmp-root", type=pathlib.Path, default=None)
    args = ap.parse_args()

    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    tmp_root = args.tmp_root
    if tmp_root is None and pathlib.Path("/dev/shm").is_dir():
        tmp_root = pathlib.Path("/dev/shm")

    with tempfile.TemporaryDirectory(prefix="bb_seed_", dir=tmp_root) as td:
        root = pathlib.Path(td)

        # 1. Valid single-segment telemetry (10 records = 704 B)
        d1 = root / "s1"
        d1.mkdir()
        run_writer_pair(args.build_dir, d1, f"/bb_seed_1_{os.getpid()}", count=10, epoch=1001)
        seg1 = (d1 / "bb_seg_000001.wal").read_bytes()
        write_seed(out_dir, "seed_01_valid_telem", 0x00, seg1)

        # 2. Segment containing real PAD records (4096 B block)
        d2 = root / "s2"
        d2.mkdir()
        pad_ok = False
        try:
            run_writer_pair(
                args.build_dir, d2, f"/bb_seed_2_{os.getpid()}",
                count=5, epoch=1002, mode="odirect",
            )
            seg2 = (d2 / "bb_seg_000001.wal").read_bytes()
            if len(seg2) >= 4096:
                write_seed(out_dir, "seed_02_odirect_pad", 0x00, seg2[:4096])
                pad_ok = True
        except RuntimeError:
            pad_ok = False
        if not pad_ok:
            # Fallback if O_DIRECT is unsupported on the host FS (e.g. EINVAL on tmpfs)
            pad_rec = make_pad_record()
            # Keep exact 64 B header + 5 valid records + PAD records to 1024 B (16 slots)
            body = seg1[: 64 + 5 * REC_SIZE] + pad_rec * 10
            write_seed(out_dir, "seed_02_odirect_pad", 0x00, body)

        # 3. Multi-epoch 2-segment fixture (epoch 2001 -> epoch 2002)
        d3 = root / "s3"
        d3.mkdir()
        run_writer_pair(args.build_dir, d3, f"/bb_seed_3a_{os.getpid()}", count=8, epoch=2001)
        run_writer_pair(args.build_dir, d3, f"/bb_seed_3b_{os.getpid()}", count=8, epoch=2002)
        segs3 = sorted(d3.glob("bb_seg_*.wal"))
        assert len(segs3) >= 2, f"expected >=2 segments, got {segs3}"
        # Keep equal-sized 64 B-aligned halves so fuzz_recover splits cleanly at segment boundary
        a = segs3[0].read_bytes()
        b = segs3[1].read_bytes()
        min_len = min(len(a), len(b))
        write_seed(out_dir, "seed_03_multi_epoch", 0x01, a[:min_len] + b[:min_len])

        # 4. Empty segment (0 B)
        write_seed(out_dir, "seed_04_empty_seg", 0x00, b"")

        # 5. Partial header (31 B)
        write_seed(out_dir, "seed_05_partial_hdr", 0x00, seg1[:31])

        # 6. Header-only segment (64 B)
        write_seed(out_dir, "seed_06_header_only", 0x00, seg1[:64])

        # 7. Truncated record (header + 1 record + 23 B)
        write_seed(out_dir, "seed_07_truncated_rec", 0x00, seg1[: 64 + 64 + 23])

        # 8. Bit flip inside sealed segment (2-seg STRICT)
        flipped = bytearray(a[:min_len])
        if len(flipped) > 80:
            flipped[80] ^= 0x01
        write_seed(out_dir, "seed_08_bitflip_strict", 0x01, bytes(flipped) + b[:min_len])

        # 9. Mid-segment zero hole (header + rec1 + 64 zero bytes + rec2)
        zero_hole = seg1[:128] + (b"\x00" * REC_SIZE) + seg1[128:192]
        write_seed(out_dir, "seed_09_zero_hole", 0x00, zero_hole)

        # 10. Torn zero tail in CRASH_TOLERANT mode (ctrl = 0x04)
        torn_ct = seg1[:256] + (b"\x00" * 128)
        write_seed(out_dir, "seed_10_torn_tail_ct", 0x04, torn_ct)

    seeds = sorted(p for p in out_dir.iterdir() if p.is_file())
    for s in seeds:
        print(f"  {s.name}: {s.stat().st_size} B")
    print(f"Generated {len(seeds)} fuzz corpus seeds in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
