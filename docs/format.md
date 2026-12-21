# WAL Binary Format (`BBWAL001`)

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
00000000  42 42 57 41 4c 30 30 31 01 00 00 00 01 00 00 00  |BBWAL001........|
00000010  11 27 00 00 00 00 00 00 00 00 00 00 00 00 00 00  |.'..............|
00000020  39 c9 c0 f8 12 41 f3 18 74 05 7e d2 20 de 47 ae  |9....A..t.~. .G.|
00000030  96 0c ed a4 02 b3 e5 c3 00 00 00 00 af 63 3d 51  |.............c=Q|
```

Decoded values:
- `magic`: `"BBWAL001"`
- `version`: `1`
- `segment_id`: `1`
- `ring_epoch`: `10001`
- `prev_last_seq`: `0`
- `created_real_ns`: `1797852225989560633`
- `boot_id`: `74057ed220de47ae960ceda402b3e5c3`
- `reserved`: `0`
- `header_crc32c`: `0x513d63af` (verified against independent CRC-32C)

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
00000040  31 52 42 42 01 00 00 00 01 00 00 00 00 00 00 00  |1RBB............|
00000050  1d d1 30 5c 9c 0c 00 00 1a fc ff ff f3 01 00 00  |..0\............|
00000060  cc 03 00 00 82 ec ff ff bf 09 00 00 07 00 00 00  |................|
00000070  b1 04 00 00 b9 0b cf 39 7d 01 00 00 07 f4 1a 1e  |.......9}.......|
00000080  31 52 42 42 01 00 00 00 02 00 00 00 00 00 00 00  |1RBB............|
00000090  25 56 32 5c 9c 0c 00 00 1c fc ff ff f2 01 00 00  |%V2\............|
000000a0  cc 03 00 00 8c ec ff ff ba 09 00 00 0e 00 00 00  |................|
000000b0  b2 04 00 00 ba 0b ce 39 7e 01 00 00 5c bc b3 e8  |.......9~...\...|
```

Record 1 decoded:
- `magic`: `0x42425231` (mnemonic `"BBR1"`, stored LE bytes `31 52 42 42`, ASCII `"1RBB"`)
- `event_type`: `1` (`TELEM`)
- `flags`: `0x0000`
- `seq`: `1`
- `ts_mono_ns`: `13865701134621`
- `accel_mg`: `[-998, 499, 972]`
- `gyro_mdps`: `[-4990, 2495, 7]`
- `speed_cmps`: `1201` (`12.01 m/s`)
- `rpm`: `3001`
- `voltage_mv`: `14799`
- `temp_ddegc`: `381` (`38.1 C`)
- `status_bits`: `0x0000`
- `crc32c`: `0x1e1af407` (verified against independent CRC-32C)

---

## Alignment `PAD` Record (`BB_EVT_PAD = 5`)

In `odirect` mode, every write must be a multiple of `4096` bytes (`64` records). Rather than rewriting a partial block in place (which would risk corrupting previously synced data on power loss), `bb_writer` fills remaining slots in the current 4 KiB block with valid-CRC `PAD` records (`event_type = 5`, `seq = 0`, zeroed payload) and advances to the next block boundary.

Source: *writer-generated O_DIRECT segment*.

```text
00000140  31 52 42 42 05 00 00 00 00 00 00 00 00 00 00 00  |1RBB............|
00000150  06 55 79 5c 9c 0c 00 00 00 00 00 00 00 00 00 00  |.Uy\............|
00000160  00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00  |................|
00000170  00 00 00 00 00 00 00 00 00 00 00 00 50 84 00 0d  |............P...|
```

Decoded:
- `magic`: `0x42425231` (mnemonic `"BBR1"`, stored LE bytes `31 52 42 42`, ASCII `"1RBB"`)
- `event_type`: `5` (`BB_EVT_PAD`)
- `seq`: `0`
- `ts_mono_ns`: `13865705886982`
- `crc32c`: `0x0d008450` (verified against independent CRC-32C)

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
