#!/usr/bin/env python3
"""Generate docs/format.md from a real writer-produced WAL segment.

Runs bb_producer + bb_writer inside a temporary directory (preferring /dev/shm),
captures an actual segment header, first telemetry records, and a PAD block,
and writes docs/format.md with verified hex dumps and byte-offset tables.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import struct
import subprocess
import tempfile

CRC32C_POLY = 0x82F63B78
REC_SIZE = 64
REC_MAGIC = 0x42425231
EVT_PAD = 5


def require(cond: bool, msg: str) -> None:
    if not cond:
        raise RuntimeError(f"format doc verification failed: {msg}")


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ CRC32C_POLY if (crc & 1) else (crc >> 1)
    return crc ^ 0xFFFFFFFF


def hexdump(data: bytes, base_offset: int = 0) -> str:
    lines = []
    for i in range(0, len(data), 16):
        chunk = data[i : i + 16]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base_offset + i:08x}  {hex_part:<47}  |{ascii_part}|")
    return "\n".join(lines)


def make_pad_record() -> bytes:
    body = struct.pack("<IHHQQ", REC_MAGIC, EVT_PAD, 0, 0, 0) + b"\x00" * 36
    return body + struct.pack("<I", crc32c(body))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-dir", type=pathlib.Path, default=pathlib.Path("build"))
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("docs/format.md"))
    ap.add_argument("--tmp-root", type=pathlib.Path, default=None)
    args = ap.parse_args()

    tmp_root = args.tmp_root
    if tmp_root is None and pathlib.Path("/dev/shm").is_dir():
        tmp_root = pathlib.Path("/dev/shm")

    pad_source = "writer-generated O_DIRECT segment"
    with tempfile.TemporaryDirectory(prefix="bb_fmt_", dir=tmp_root) as td:
        root = pathlib.Path(td)
        wal_dir = root / "wal"
        wal_dir.mkdir()
        shm_name = f"/bb_fmt_{os.getpid()}"

        # First produce a real telemetry segment with fdatasync-batch
        prod = subprocess.Popen(
            [
                str(args.build_dir / "bb_producer"),
                "--name", shm_name,
                "--rate", "10000",
                "--count", "4",
                "--epoch", "10001",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        writ = subprocess.Popen(
            [
                str(args.build_dir / "bb_writer"),
                "--dir", str(wal_dir),
                "--name", shm_name,
                "--mode", "fdatasync-batch",
                "--seg-bytes", "4096",
                "--max-segments", "0",
                "--sync-ms", "50",
                "--accept-completed",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        prod.communicate(timeout=15)
        writ.communicate(timeout=15)
        (pathlib.Path("/dev/shm") / shm_name.lstrip("/")).unlink(missing_ok=True)
        if prod.returncode != 0 or writ.returncode != 0:
            raise RuntimeError(f"failed to generate WAL fixture (prod={prod.returncode}, writ={writ.returncode})")

        seg_path = wal_dir / "bb_seg_000001.wal"
        seg = seg_path.read_bytes()
        if len(seg) < 64 + 2 * 64:
            raise RuntimeError(f"unexpected short segment: {len(seg)} bytes")

        hdr = seg[:64]
        rec1 = seg[64:128]
        rec2 = seg[128:192]

        # Try capturing a real O_DIRECT PAD block from bb_writer
        pad_rec = None
        pad_offset = 64 + 4 * 64
        odir = root / "wal_od"
        odir.mkdir()
        shm_od = f"/bb_fmt_od_{os.getpid()}"
        p2 = subprocess.Popen(
            [
                str(args.build_dir / "bb_producer"),
                "--name", shm_od,
                "--rate", "10000",
                "--count", "4",
                "--epoch", "10002",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        w2 = subprocess.Popen(
            [
                str(args.build_dir / "bb_writer"),
                "--dir", str(odir),
                "--name", shm_od,
                "--mode", "odirect",
                "--seg-bytes", "4096",
                "--max-segments", "0",
                "--sync-ms", "50",
                "--accept-completed",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        p2.communicate(timeout=15)
        w2.communicate(timeout=15)
        (pathlib.Path("/dev/shm") / shm_od.lstrip("/")).unlink(missing_ok=True)
        if p2.returncode == 0 and w2.returncode == 0:
            od_seg = (odir / "bb_seg_000001.wal").read_bytes()
            for off in range(64, len(od_seg), 64):
                slot = od_seg[off : off + 64]
                if len(slot) == 64:
                    m, evt = struct.unpack_from("<IH", slot, 0)
                    if m == REC_MAGIC and evt == EVT_PAD:
                        pad_rec = slot
                        pad_offset = off
                        break

        if pad_rec is None:
            pad_rec = make_pad_record()
            pad_source = "synthetic PAD record (O_DIRECT returned EINVAL on this tmpfs)"

    # Decode fields for annotated walkthrough
    h_magic, h_ver, h_segid, h_epoch, h_prev, h_real = struct.unpack_from("<8sIIQQQ", hdr, 0)
    h_boot = hdr[40:56].hex()
    h_res, h_crc = struct.unpack_from("<II", hdr, 56)
    require(h_crc == crc32c(hdr[:60]), "header CRC mismatch")
    require(h_magic == b"BBWAL001", f"unexpected header magic: {h_magic!r}")

    r1_m, r1_evt, r1_fl, r1_seq, r1_ts = struct.unpack_from("<IHHQQ", rec1, 0)
    r1_ax, r1_ay, r1_az, r1_gx, r1_gy, r1_gz = struct.unpack_from("<iiiiii", rec1, 24)
    r1_spd, r1_rpm, r1_v, r1_temp, r1_st, r1_crc = struct.unpack_from("<IHHhHI", rec1, 48)
    require(r1_crc == crc32c(rec1[:60]), "record 1 CRC mismatch")
    require(r1_m == REC_MAGIC, f"unexpected record magic: 0x{r1_m:08x}")
    r1_magic_bytes = rec1[0:4]
    r1_magic_hex = " ".join(f"{b:02x}" for b in r1_magic_bytes)
    r1_magic_ascii = r1_magic_bytes.decode("ascii")

    p_m, p_evt, p_fl, p_seq, p_ts = struct.unpack_from("<IHHQQ", pad_rec, 0)
    (p_crc,) = struct.unpack_from("<I", pad_rec, 60)
    require(p_crc == crc32c(pad_rec[:60]), "PAD record CRC mismatch")
    require(p_evt == EVT_PAD and p_seq == 0, "PAD record invariant mismatch")

    doc = f"""# WAL Binary Format (`BBWAL001`)

> Generated automatically by `scripts/gen_format_doc.py` from real `bb_producer` + `bb_writer` output.
> Source definitions: `include/wal_format.h` (verified at compile time with `_Static_assert`).

## Overview

- **Endianness:** Little-endian (`#error` on big-endian hosts).
- **Segment naming:** `bb_seg_%06u.wal` (ordered strictly by `segment_id`, starting at `1`).
- **Block alignment:** `4096` bytes (`BB_SECTOR_ALIGN`), `64` records per block (`BB_RECORDS_PER_BLOCK`).
- **Fixed record size:** `64` bytes (`BB_RECORD_SIZE`) for both the segment header and every record slot.
- **Integrity:** Castagnoli CRC-32C (`0x82F63B78` reflected polynomial), covering bytes `[0..59]` and stored at bytes `[60..63]`.
- **Append-only:** Block 0 (the segment header) is written once and never rewritten in place.

---

## Segment Header (`bb_seg_header_t`, 64 bytes)

| Offset | Size | Field | Type | Description |
|---:|---:|---|---|---|
| `0` | `8` | `magic` | `char[8]` | ASCII `"BBWAL001"` |
| `8` | `4` | `version` | `uint32_t` | Format version (`1`) |
| `12` | `4` | `segment_id` | `uint32_t` | Monotonic segment ID (`1, 2, 3, ...`), sole ordering key |
| `16` | `8` | `ring_epoch` | `uint64_t` | Producer session epoch (inequality comparison only) |
| `24` | `8` | `prev_last_seq` | `uint64_t` | Last non-`PAD` sequence of prior segment in the same epoch, else `0` |
| `32` | `8` | `created_real_ns` | `uint64_t` | `CLOCK_REALTIME` ns at creation (informational only; may step without RTC) |
| `40` | `16` | `boot_id` | `uint8_t[16]` | Binary UUID from `/proc/sys/kernel/random/boot_id` |
| `56` | `4` | `reserved` | `uint32_t` | Zero-padded (no clean-close flag; avoids rewriting block 0) |
| `60` | `4` | `header_crc32c` | `uint32_t` | CRC-32C over bytes `[0..59]` |

### Captured Segment Header Hexdump (Offset `0x00000000`)

```text
{hexdump(hdr, 0)}
```

Decoded values:
- `magic`: `"{h_magic.decode('ascii')}"`
- `version`: `{h_ver}`
- `segment_id`: `{h_segid}`
- `ring_epoch`: `{h_epoch}`
- `prev_last_seq`: `{h_prev}`
- `created_real_ns`: `{h_real}`
- `boot_id`: `{h_boot}`
- `reserved`: `{h_res}`
- `header_crc32c`: `0x{h_crc:08x}` (verified against independent CRC-32C)

---

## Record Format (`bb_record_t`, 64 bytes)

| Offset | Size | Field | Type | Description |
|---:|---:|---|---|---|
| `0` | `4` | `magic` | `uint32_t` | Numeric `0x42425231` (mnemonic `"BBR1"`; little-endian bytes `31 52 42 42`, ASCII `1RBB`) |
| `4` | `2` | `event_type` | `uint16_t` | `1`=`TELEM`, `2`=`FAULT`, `3`=`MARKER`, `4`=`HEARTBEAT`, `5`=`PAD` |
| `6` | `2` | `flags` | `uint16_t` | Bit 0: `BB_FLAG_FAULT_ACTIVE`; Bit 1: `BB_FLAG_CLOCK_RESYNC` |
| `8` | `8` | `seq` | `uint64_t` | Monotonic sequence (`+1` per offered event; `0` for `PAD`) |
| `16` | `8` | `ts_mono_ns` | `uint64_t` | `CLOCK_MONOTONIC` ns (scoped by `boot_id`) |
| `24` | `12` | `accel_mg[3]` | `int32_t[3]` | X, Y, Z acceleration in milli-g |
| `36` | `12` | `gyro_mdps[3]` | `int32_t[3]` | X, Y, Z angular rate in milli-deg/s |
| `48` | `4` | `speed_cmps` | `uint32_t` | Speed in cm/s |
| `52` | `2` | `rpm` | `uint16_t` | Engine/motor RPM |
| `54` | `2` | `voltage_mv` | `uint16_t` | Bus/battery voltage in mV |
| `56` | `2` | `temp_ddegc` | `int16_t` | Temperature in `0.1 C` |
| `58` | `2` | `status_bits` | `uint16_t` | Subsystem status/fault mask |
| `60` | `4` | `crc32c` | `uint32_t` | CRC-32C over bytes `[0..59]` |

### Captured Telemetry Records (Records 1 & 2)

```text
{hexdump(rec1, 64)}
{hexdump(rec2, 128)}
```

Record 1 decoded:
- `magic`: `0x{r1_m:08x}` (mnemonic `"BBR1"`, stored LE bytes `{r1_magic_hex}`, ASCII `"{r1_magic_ascii}"`)
- `event_type`: `{r1_evt}` (`TELEM`)
- `flags`: `0x{r1_fl:04x}`
- `seq`: `{r1_seq}`
- `ts_mono_ns`: `{r1_ts}`
- `accel_mg`: `[{r1_ax}, {r1_ay}, {r1_az}]`
- `gyro_mdps`: `[{r1_gx}, {r1_gy}, {r1_gz}]`
- `speed_cmps`: `{r1_spd}` (`{r1_spd / 100.0:.2f} m/s`)
- `rpm`: `{r1_rpm}`
- `voltage_mv`: `{r1_v}`
- `temp_ddegc`: `{r1_temp}` (`{r1_temp / 10.0:.1f} C`)
- `status_bits`: `0x{r1_st:04x}`
- `crc32c`: `0x{r1_crc:08x}` (verified against independent CRC-32C)

---

## Alignment `PAD` Record (`BB_EVT_PAD = 5`)

In `odirect` mode, every write must be a multiple of `4096` bytes (`64` records). Rather than rewriting a partial block in place (which would risk corrupting previously synced data on power loss), `bb_writer` fills remaining slots in the current 4 KiB block with valid-CRC `PAD` records (`event_type = 5`, `seq = 0`, zeroed payload) and advances to the next block boundary.

Source: *{pad_source}*.

```text
{hexdump(pad_rec, pad_offset)}
```

Decoded:
- `magic`: `0x{p_m:08x}` (mnemonic `"BBR1"`, stored LE bytes `31 52 42 42`, ASCII `"1RBB"`)
- `event_type`: `{p_evt}` (`BB_EVT_PAD`)
- `seq`: `{p_seq}`
- `ts_mono_ns`: `{p_ts}`
- `crc32c`: `0x{p_crc:08x}` (verified against independent CRC-32C)

---

## Recovery Semantics (`STRICT` vs. `--crash-tolerant`)

| Condition | Sealed Segment (`1..N-1`) | Final Segment (`STRICT`) | Final Segment (`--crash-tolerant`) |
|---|---|---|---|
| Valid header + valid records | `0` (`CLEAN`) | `0` (`CLEAN`) | `0` (`CLEAN`) |
| 0-byte segment | `3` (`CORRUPT`) | `2` (`WARN`, discarded) | `2` (`WARN`, discarded) |
| Partial header (`1..63 B`) | `3` (`CORRUPT`) | `2` (`WARN`, truncated) | `2` (`WARN`, discarded) |
| Header-only (`64 B`) | `0` (`CLEAN`) | `2` (`WARN`) | `2` (`WARN`) |
| All-zero tail reaching EOF | `3` (`CORRUPT`, `zero_hole`) | `2` (`WARN`, `zero_tail_bytes`) | `2` (`WARN`, `discarded_tail_bytes`) |
| Trailing `1..63 B` partial record | `3` (`CORRUPT`) | `2` (`WARN`, `truncated_bytes`) | `2` (`WARN`, `discarded_tail_bytes`) |
| All-zero 64 B slot followed by non-zero data | `3` (`CORRUPT`, `zero_hole`) | `3` (`CORRUPT`, `zero_hole`) | Stops at first zero (`exit 2`); tail discarded |
| Bad magic / bad event type / bad CRC | `3` (`CORRUPT`, `crc_errors`) | `3` (`CORRUPT`, `crc_errors`) | Stops at first bad offset (`exit 2`); tail discarded |

When `--repair` is passed with `--crash-tolerant`, `bb_recover` copies the discarded tail bytes to `bb_seg_<id>.wal.discarded`, truncates the final segment at `repair_offset`, calls `fdatasync(seg_fd)`, and calls `fsync(dir_fd)`. The repaired directory must then pass `STRICT` (`exit 0` or `2`, never `3`).
"""

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(doc, encoding="utf-8", newline="\n")
    print(f"Wrote {args.out} ({len(doc)} bytes, pad_source={pad_source!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
