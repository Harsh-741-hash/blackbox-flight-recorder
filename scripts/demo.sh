#!/usr/bin/env bash
# Black-Box Flight Recorder — polished 3-pane tmux demo (RAM-backed tmpfs fixture).
# Demonstrates genuine execution of:
#   Scene 1: Normal telemetry streaming + live SHM ring + live oracle synced_seq
#   Scene 2: SIGKILL on bb_writer -> real SHM ring backlog accumulation (~34%)
#   Scene 3: Replacement bb_writer restart -> real backlog drainage & seal
#   Scene 4: Strict recovery verification (explicit non-assert checks, PYTHONOPTIMIZE-safe)
#   Scene 5: Single-bit flip in isolated copy of sealed seg 1 -> STRICT exit 3 CRC catch
#   Scene 6: Aligned 10-record table from genuine bb_recover --dump-last 10
#   Scene 7: Final verification card ending on Done
#
# Note: Isolated tmpfs fixture (process-crash & CRC detection demo, NOT physical
# microSD power-loss resilience). Leaves zero stale sessions, files, or SHM objects.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${BB_DEMO_BIN:-${ROOT}/build}"
SESSION="bb_demo_$$"
WORK="$(mktemp -d /dev/shm/bb_demo.XXXXXX)"
RING="/bb_demo_$$"
RING_PATH="/dev/shm${RING}"
WAL_DIR="${WORK}/wal"
CORRUPT_DIR="${WORK}/corrupt"
P_LOG="${WORK}/prod.out"
W1_LOG="${WORK}/w1.out"
W2_LOG="${WORK}/w2.out"
ORACLE1="${WORK}/oracle1.log"
ORACLE2="${WORK}/oracle2.log"
STATUS_FILE="${WORK}/writer.status"
ORACLE_ACTIVE="${WORK}/oracle.active"
DONE_FLAG="${WORK}/done"
RC_FILE="${WORK}/demo.rc"
ERR_FILE="${WORK}/demo.err"
P_PID_FILE="${WORK}/p.pid"
W_PID_FILE="${WORK}/w.pid"
FINAL_JSON="${WORK}/final_recover.json"
CORR_JSON="${WORK}/corrupt_recover.json"
DUMP_TXT="${WORK}/dump10.txt"
_CLEANED=0

cleanup() {
    local orig_rc=$?
    if [[ "${_CLEANED}" -eq 1 ]]; then
        return "${orig_rc}"
    fi
    _CLEANED=1
    set +e
    touch "${DONE_FLAG}" 2>/dev/null || true
    for pf in "${P_PID_FILE}" "${W_PID_FILE}"; do
        if [[ -f "${pf}" ]]; then
            local pid
            pid="$(cat "${pf}" 2>/dev/null || true)"
            # Verify PID is a child owned by this demo work dir before signaling
            if [[ -n "${pid}" && "${pid}" =~ ^[0-9]+$ ]] && kill -0 "${pid}" 2>/dev/null; then
                local cmdline=""
                if [[ -r "/proc/${pid}/cmdline" ]]; then
                    cmdline="$(tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null || true)"
                fi
                if [[ "${cmdline}" == *"${RING}"* || "${cmdline}" == *"${WAL_DIR}"* ]]; then
                    kill -TERM "${pid}" 2>/dev/null || true
                    sleep 0.1
                    kill -KILL "${pid}" 2>/dev/null || true
                    wait "${pid}" 2>/dev/null || true
                fi
            fi
        fi
    done
    tmux kill-session -t "${SESSION}" 2>/dev/null || true
    rm -f "${RING_PATH}" 2>/dev/null || true
    rm -rf "${WORK}" 2>/dev/null || true
    return "${orig_rc}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for cmd in tmux python3 sha256sum; do
    command -v "${cmd}" >/dev/null 2>&1 || { echo "Missing required command: ${cmd}" >&2; exit 1; }
done
for b in bb_producer bb_writer bb_recover; do
    [[ -x "${BIN}/${b}" ]] || { echo "Missing binary: ${BIN}/${b} (run make)" >&2; exit 1; }
done

mkdir -p "${WAL_DIR}"
echo "INITIALIZING" > "${STATUS_FILE}"
echo "${ORACLE1}" > "${ORACLE_ACTIVE}"
export PS1='$ '

# ---- LEFT PANE: 01 LIVE TELEMETRY (real SHM ring counters) ----
cat > "${WORK}/left.sh" <<'EOF'
#!/usr/bin/env bash
set -u
RING_PATH="$1"
DONE_FLAG="$2"
printf '\033[1;36m01  LIVE TELEMETRY\033[0m\n'
printf '\033[2mRate: 10,000 ev/s  |  64 B/rec\033[0m\n'
printf '\033[2mRing: 65,536 slots (4 MiB)\033[0m\n'
while [[ ! -f "${DONE_FLAG}" ]]; do
    python3 - "${RING_PATH}" <<'PY'
import os, struct, sys
p = sys.argv[1]
if not os.path.exists(p) or os.path.getsize(p) < 200:
    print("\033[5;1H\033[2mWaiting for producer...\033[0m\033[K")
    sys.exit(0)
with open(p, "rb") as f:
    d = f.read(200)
head = struct.unpack_from("<Q", d, 64)[0]
tail = struct.unpack_from("<Q", d, 128)[0]
drop = struct.unpack_from("<Q", d, 192)[0]
used = max(0, head - tail)
pct = min(100.0, 100.0 * used / 65536.0)
filled = int(round(pct / 5.0))
bar = "#" * filled + "-" * (20 - filled)
col = "\033[1;32m" if pct < 10 else ("\033[1;33m" if pct < 60 else "\033[1;31m")
print(f"\033[5;1HProduced (head):  {head:>10,}\033[K")
print(f"\033[6;1HDrained  (tail):  {tail:>10,}\033[K")
print(f"\033[7;1HDropped:          {drop:>10,}\033[K")
print(f"\033[8;1HBacklog:          {used:>10,}\033[K")
print(f"\033[10;1H\033[1mRING BUFFER\033[0m\033[K")
print(f"\033[11;1H{col}[{bar}] {pct:5.1f}%\033[0m\033[K")
print(f"\033[13;1H\033[2mLock-free SPSC (C11 atomics)\033[0m\033[K")
print(f"\033[14;1H\033[2mFixture: RAM-backed tmpfs\033[0m\033[K", end="", flush=True)
PY
    sleep 0.12
done
EOF
chmod +x "${WORK}/left.sh"

# ---- TOP-RIGHT PANE: 02 WAL WRITER (real segment files + real oracle synced_seq) ----
cat > "${WORK}/top.sh" <<'EOF'
#!/usr/bin/env bash
set -u
WAL_DIR="$1"
STATUS_FILE="$2"
ORACLE_ACTIVE="$3"
DONE_FLAG="$4"
clear
while [[ ! -f "${DONE_FLAG}" ]]; do
    st="$(cat "${STATUS_FILE}" 2>/dev/null || echo 'INIT')"
    segs="$(find "${WAL_DIR}" -maxdepth 1 -name 'bb_seg_*.wal' 2>/dev/null | wc -l)"
    bytes="$(du -sb "${WAL_DIR}" 2>/dev/null | awk '{print $1}')"
    bytes="${bytes:-0}"
    of="$(cat "${ORACLE_ACTIVE}" 2>/dev/null || true)"
    sync_seq="0"
    if [[ -n "${of}" && -f "${of}" ]]; then
        last_line="$(tail -n 1 "${of}" 2>/dev/null || true)"
        if [[ "${last_line}" == synced_seq=* ]]; then
            sync_seq="${last_line#synced_seq=}"
        fi
    fi
    python3 - "${st}" "${segs}" "${bytes}" "${sync_seq}" <<'PY'
import sys
st, segs, bytes_n, sync_s = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
if "OFFLINE" in st or "SIGKILL" in st or "FAILED" in st:
    col = "\033[1;31m"
elif "RESTARTING" in st or "DRAINING" in st or "VERIFYING" in st:
    col = "\033[1;33m"
elif "VERIFIED" in st or "RUNNING" in st:
    col = "\033[1;32m"
else:
    col = "\033[1;37m"
print("\033[1;1H\033[1;36m02  WAL WRITER\033[0m\033[K")
print(f"\033[3;1HStatus:     {col}{st}\033[0m\033[K")
print(f"\033[4;1HMode:       fdatasync-batch (100 ms)\033[K")
print(f"\033[5;1HSynced seq: {sync_s:>10,}  (oracle)\033[K")
print(f"\033[6;1HSegments:   {segs:>10,}  (64 KiB cap)\033[K")
print(f"\033[7;1HWAL size:   {bytes_n:>10,}  bytes\033[K", end="", flush=True)
PY
    sleep 0.12
done
EOF
chmod +x "${WORK}/top.sh"

# ---- BOTTOM-RIGHT PANE: 03 FAULT & RECOVERY (genuine commands + explicit non-assert checks) ----
cat > "${WORK}/main.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PS1='$ '
BIN="${BIN}"
RING="${RING}"
RING_PATH="${RING_PATH}"
WAL_DIR="${WAL_DIR}"
CORRUPT_DIR="${CORRUPT_DIR}"
P_LOG="${P_LOG}"
W1_LOG="${W1_LOG}"
W2_LOG="${W2_LOG}"
ORACLE1="${ORACLE1}"
ORACLE2="${ORACLE2}"
STATUS_FILE="${STATUS_FILE}"
ORACLE_ACTIVE="${ORACLE_ACTIVE}"
DONE_FLAG="${DONE_FLAG}"
RC_FILE="${RC_FILE}"
ERR_FILE="${ERR_FILE}"
P_PID_FILE="${P_PID_FILE}"
W_PID_FILE="${W_PID_FILE}"
FINAL_JSON="${FINAL_JSON}"
CORR_JSON="${CORR_JSON}"
DUMP_TXT="${DUMP_TXT}"

finish_trap() {
    local rc=\$?
    echo "\${rc}" > "\${RC_FILE}"
    if [[ "\${rc}" -ne 0 ]]; then
        echo "VERIFICATION FAILED" > "\${STATUS_FILE}"
        echo "Demo pane failed with rc=\${rc}" >> "\${ERR_FILE}"
    fi
    touch "\${DONE_FLAG}" 2>/dev/null || true
}
trap finish_trap EXIT

hdr() { printf '\033[1;36m03  FAULT & RECOVERY\033[0m\n'; }
say() { printf '\033[1;37m%s\033[0m\n' "\$1"; }
warn(){ printf '\033[1;33m%s\033[0m\n' "\$1"; }
bad() { printf '\033[1;31m%s\033[0m\n' "\$1"; }
dim() { printf '\033[2m%s\033[0m\n' "\$1"; }

# ---- SCENE 1: NORMAL OPERATION ----
clear; hdr; echo
say "BLACK BOX FLIGHT RECORDER"
dim "Crash-safe telemetry logging on Raspberry Pi 5"
echo
echo "\${ORACLE1}" > "\${ORACLE_ACTIVE}"
echo "STARTING" > "\${STATUS_FILE}"
"\${BIN}/bb_writer" --name "\${RING}" --dir "\${WAL_DIR}" \\
    --mode fdatasync-batch --sync-ms 100 --seg-bytes 65536 --max-segments 0 \\
    --oracle "\${ORACLE1}" --exit-on-idle 0 > "\${W1_LOG}" 2>&1 &
W1_PID=\$!
echo "\${W1_PID}" > "\${W_PID_FILE}"
sleep 0.12
kill -0 "\${W1_PID}"
"\${BIN}/bb_producer" --name "\${RING}" --rate 10000 --count 55000 > "\${P_LOG}" 2>&1 &
P_PID=\$!
echo "\${P_PID}" > "\${P_PID_FILE}"
sleep 0.08
kill -0 "\${P_PID}"
echo "RUNNING" > "\${STATUS_FILE}"
echo "\$ bb_producer --rate 10000 --count 55000"
echo "\$ bb_writer --mode fdatasync-batch --seg-bytes 65536"
dim "Streaming to isolated RAM-backed tmpfs fixture..."
sleep 2.1

# ---- SCENE 2: WRITER CRASH (SIGKILL) ----
clear; hdr; echo
warn "FAULT 01 — WRITER TERMINATED"
echo "\$ kill -9 \${W1_PID}"
echo "SIGKILL RECEIVED" > "\${STATUS_FILE}"
kill -9 "\${W1_PID}"
set +e
wait "\${W1_PID}" 2>/dev/null
W1_RC=\$?
set -e
if [[ "\${W1_RC}" -ne 137 ]]; then
    bad "Unexpected writer exit status: \${W1_RC} (expected 137)"
    exit 1
fi
echo "WRITER OFFLINE" > "\${STATUS_FILE}"
bad "bb_writer terminated (exit \${W1_RC}, SIGKILL)"
dim "Producer still live — SHM ring buffering backlog..."
sleep 2.4

# ---- SCENE 3: AUTOMATIC RESTART & DRAIN ----
clear; hdr; echo
warn "RESTARTING WRITER"
dim "Auto-repairing WAL & draining buffered telemetry..."
echo "\${ORACLE2}" > "\${ORACLE_ACTIVE}"
echo "RESTARTING" > "\${STATUS_FILE}"
echo "\$ bb_writer --mode fdatasync-batch --seg-bytes 65536"
"\${BIN}/bb_writer" --name "\${RING}" --dir "\${WAL_DIR}" \\
    --mode fdatasync-batch --sync-ms 100 --seg-bytes 65536 --max-segments 0 \\
    --oracle "\${ORACLE2}" --exit-on-idle 0 > "\${W2_LOG}" 2>&1 &
W2_PID=\$!
echo "\${W2_PID}" > "\${W_PID_FILE}"
sleep 0.15
kill -0 "\${W2_PID}"
echo "DRAINING BACKLOG" > "\${STATUS_FILE}"
wait "\${P_PID}"
wait "\${W2_PID}"

# ---- SCENE 4: VERIFY ALL RECOVERY INVARIANTS (BEFORE publishing RECOVERY VERIFIED) ----
echo "VERIFYING RECOVERY" > "\${STATUS_FILE}"
"\${BIN}/bb_recover" --dir "\${WAL_DIR}" --json > "\${FINAL_JSON}"
clear; hdr; echo
python3 - "\${P_LOG}" "\${W2_LOG}" "\${RING_PATH}" "\${FINAL_JSON}" <<'PY'
import json, struct, sys

def require(cond, msg):
    if not cond:
        print(f"\033[1;31mINVARIANT FAILED: {msg}\033[0m", file=sys.stderr)
        raise SystemExit(1)

p_lines = [l for l in open(sys.argv[1]).read().splitlines() if l.strip()]
w_lines = [l for l in open(sys.argv[2]).read().splitlines() if l.strip()]
require(bool(p_lines), "missing producer JSON output")
require(bool(w_lines), "missing replacement writer JSON output")
p = json.loads(p_lines[-1])
w2 = json.loads(w_lines[-1])
with open(sys.argv[3], "rb") as f:
    d = f.read(200)
require(len(d) == 200, f"short SHM header read: {len(d)}")
head = struct.unpack_from("<Q", d, 64)[0]
tail = struct.unpack_from("<Q", d, 128)[0]
r = json.loads(open(sys.argv[4]).read())

require(p["offered"] == p["enqueued"] + p["dropped"], f"offered mismatch: {p}")
require(p["dropped"] == 0, f"unexpected drops: {p['dropped']}")
require(head == tail == p["enqueued"], f"ring not drained: head={head} tail={tail} enq={p['enqueued']}")
require(w2.get("rc") == 0, f"writer #2 rc != 0: {w2}")
require(r.get("exit_code") == 0, f"STRICT exit != 0: {r}")
require(r.get("unique_telemetry_records") == p["enqueued"], f"unique != enq: {r}")
require(r.get("valid_records") == r.get("unique_telemetry_records"), f"valid != unique: {r}")
require(r.get("missing_events") == 0 and r.get("seq_gaps") == 0, f"gaps/missing: {r}")
require(r.get("dup_seqs") == 0, f"unexpected dups: {r}")
require(r.get("crc_errors") == 0 and r.get("zero_holes") == 0, f"unexpected corruption: {r}")
require(r.get("discarded_records") == 0 and r.get("discarded_tail_bytes") == 0, f"discarded: {r}")
require(r.get("first_seq") == 1 and r.get("last_seq") == p["offered"], f"seq bounds: {r}")

print("\033[1;32mRECOVERY VERIFIED\033[0m")
print()
print(f" Offered records    {p['offered']:>10,}")
print(f" Recovered records  {r['unique_telemetry_records']:>10,}")
print(f" Missing records    {r['missing_events']:>10,}")
print(f" Duplicates         {r['dup_seqs']:>10,}")
print(f" CRC errors         {r['crc_errors']:>10,}")
print(f" STRICT exit code   {r['exit_code']:>10,}")
print()
print("\033[1;32m0 lost, 0 duplicates\033[0m")
print("\033[2m(RAM process-crash demo; not power loss)\033[0m")
PY
# Publish RECOVERY VERIFIED strictly AFTER all checks succeeded!
echo "RECOVERY VERIFIED" > "\${STATUS_FILE}"
sleep 3.0

# ---- SCENE 5: DELIBERATE SINGLE-BIT CORRUPTION (ISOLATED COPY) ----
clear; hdr; echo
warn "FAULT 02 — SINGLE-BIT CORRUPTION"
cp -r "\${WAL_DIR}" "\${CORRUPT_DIR}"
INTACT_HASH="\$(sha256sum "\${WAL_DIR}/bb_seg_000001.wal" | awk '{print \$1}')"
python3 - "\${CORRUPT_DIR}/bb_seg_000001.wal" "\${WAL_DIR}" <<'PY'
import os, sys

def require(cond, msg):
    if not cond:
        print(f"\033[1;31mINVARIANT FAILED: {msg}\033[0m", file=sys.stderr)
        raise SystemExit(1)

p, wal_dir = sys.argv[1], sys.argv[2]
segs = sorted(f for f in os.listdir(wal_dir) if f.startswith("bb_seg_") and f.endswith(".wal"))
require(len(segs) >= 2, f"expected >=2 segments so seg 1 is sealed, got {segs}")
sz = os.path.getsize(p)
require(sz == 65536, f"seg 1 not sealed 64 KiB: {sz}")
b = bytearray(open(p, "rb").read())
orig = b[100]
b[100] ^= 0x01  # payload byte inside record #1 (offset 64 + 36)
require(bin(orig ^ b[100]).count("1") == 1, "expected exactly 1 flipped bit")
open(p, "wb").write(b)
print("\$ flipped 1 bit at offset 100 (sealed seg 1 copy)")
PY
FLIP_HASH="\$(sha256sum "\${CORRUPT_DIR}/bb_seg_000001.wal" | awk '{print \$1}')"
set +e
"\${BIN}/bb_recover" --dir "\${CORRUPT_DIR}" --json > "\${CORR_JSON}"
CORR_RC=\$?
set -e
AFTER_INTACT_HASH="\$(sha256sum "\${WAL_DIR}/bb_seg_000001.wal" | awk '{print \$1}')"
AFTER_FLIP_HASH="\$(sha256sum "\${CORRUPT_DIR}/bb_seg_000001.wal" | awk '{print \$1}')"
python3 - "\${CORR_JSON}" "\${CORR_RC}" "\${INTACT_HASH}" "\${AFTER_INTACT_HASH}" "\${FLIP_HASH}" "\${AFTER_FLIP_HASH}" <<'PY'
import json, sys

def require(cond, msg):
    if not cond:
        print(f"\033[1;31mINVARIANT FAILED: {msg}\033[0m", file=sys.stderr)
        raise SystemExit(1)

r = json.loads(open(sys.argv[1]).read())
rc = int(sys.argv[2])
require(sys.argv[3] == sys.argv[4], "intact WAL was modified!")
require(sys.argv[5] == sys.argv[6], "STRICT modified corrupted segment!")
require(rc == 3, f"expected STRICT rc=3, got rc={rc}")
require(r.get("crc_errors") == 1, f"expected exactly 1 CRC error, got {r}")
print()
print("\033[1;31mCORRUPTION DETECTED\033[0m")
print(f" CRC-32C mismatch   {r['crc_errors']:>10,}")
print(f" STRICT exit code   {rc:>10,}")
print()
print("\033[2mCRC detects corruption; does not repair.\033[0m")
print("\033[2mIntact WAL untouched (SHA256 verified).\033[0m")
PY
sleep 3.0

# ---- SCENE 6: LAST 10 RECOVERED RECORDS (--dump-last 10) ----
"\${BIN}/bb_recover" --dir "\${WAL_DIR}" --dump-last 10 > "\${DUMP_TXT}"
clear; hdr; echo
say "RECOVERED TELEMETRY (--dump-last 10)"
python3 - "\${DUMP_TXT}" <<'PY'
import re, sys

def require(cond, msg):
    if not cond:
        print(f"\033[1;31mINVARIANT FAILED: {msg}\033[0m", file=sys.stderr)
        raise SystemExit(1)

rows = []
for line in open(sys.argv[1]).read().splitlines():
    m = re.search(r"seq=(\d+)\s+type=(\d+).*speed_cmps=(\d+)\s+rpm=(\d+)\s+v_mv=(\d+)\s+temp_dc=(-?\d+)", line)
    if m:
        seq, etype, spd, rpm, vmv, tdc = map(int, m.groups())
        rows.append((seq, etype, spd / 100.0, rpm, tdc / 10.0))
require(len(rows) == 10, f"expected 10 dumped records, got {len(rows)}")
print(f"{'SEQ':>7}  {'TYPE':>4}  {'SPEED m/s':>9}  {'RPM':>6}  {'TEMP C':>6}")
print("-" * 40)
for seq, etype, spd, rpm, tdc in rows:
    print(f"{seq:>7}  {etype:>4}  {spd:>9.2f}  {rpm:>6}  {tdc:>6.1f}")
PY
sleep 3.2

# ---- SCENE 7: FINAL VERIFICATION CARD (all values derived from actual checks) ----
clear; hdr; echo
python3 - "\${P_LOG}" "\${FINAL_JSON}" "\${CORR_JSON}" <<'PY'
import json, sys

def require(cond, msg):
    if not cond:
        print(f"\033[1;31mINVARIANT FAILED: {msg}\033[0m", file=sys.stderr)
        raise SystemExit(1)

p = json.loads(open(sys.argv[1]).read().strip().splitlines()[-1])
r = json.loads(open(sys.argv[2]).read())
c = json.loads(open(sys.argv[3]).read())
injected = 1
detected = int(c.get("crc_errors", 0))
silent = injected - detected
require(silent == 0, f"silent corruption mismatch: injected={injected} detected={detected}")
print("\033[1;37mRECORDER VERIFICATION\033[0m")
print("-" * 38)
print(f" Writer crash recovery   \033[1;32m{'PASS':>12}\033[0m")
print(f" Offered events          {p['offered']:>12,}")
print(f" Permanent loss          {r['missing_events']:>12,}")
print(f" Duplicate records       {r['dup_seqs']:>12,}")
print(f" Injected bit flip       \033[1;31m{'DETECTED':>12}\033[0m")
print(f" CRC errors caught       {detected:>12,}")
print(f" Silent corruptions      {silent:>12,}")
print("-" * 38)
print("\033[1;32mDone\033[0m")
PY
sleep 3.5
EOF
chmod +x "${WORK}/main.sh"

# Launch dedicated 3-pane tmux session (108x30 for crisp, readable README display)
# Use explicit -l sizes (not deprecated -p %) so detached tmux 3.1–3.5 never fails with "size missing".
tmux new-session -d -s "${SESSION}" -x 108 -y 30 "bash '${WORK}/left.sh' '${RING_PATH}' '${DONE_FLAG}'"
tmux set-option -t "${SESSION}" status off >/dev/null
tmux split-window -h -t "${SESSION}:0.0" -l 62 "bash '${WORK}/top.sh' '${WAL_DIR}' '${STATUS_FILE}' '${ORACLE_ACTIVE}' '${DONE_FLAG}'"
tmux split-window -v -t "${SESSION}:0.1" -l 20 "bash '${WORK}/main.sh'"
tmux select-pane -t "${SESSION}:0.2"

# Correct exit-status capture (no `if !` inversion bug!)
ATTACH_RC=0
tmux attach-session -t "${SESSION}" || ATTACH_RC=$?

if [[ ! -f "${RC_FILE}" ]]; then
    echo "ERROR: demo exited unexpectedly without status file (tmux attach rc=${ATTACH_RC})" >&2
    exit 1
fi

MAIN_RC="$(cat "${RC_FILE}")"
if [[ "${MAIN_RC}" != "0" ]]; then
    echo "ERROR: demo main pane failed with rc=${MAIN_RC}" >&2
    [[ -f "${ERR_FILE}" ]] && cat "${ERR_FILE}" >&2 || true
    exit "${MAIN_RC}"
fi
if [[ "${ATTACH_RC}" -ne 0 ]]; then
    echo "ERROR: tmux attach returned rc=${ATTACH_RC}" >&2
    exit "${ATTACH_RC}"
fi
exit 0
