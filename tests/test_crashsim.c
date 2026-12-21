#include "simfs.h"
#include "crc32c.h"
#include "recover_core.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>

enum { EVENTS = 300 };
static simfs live, crashed;
static bb_record_t events[EVENTS];
static unsigned boundaries, cases, discarded, vanished, tears;
static bb_durability_mode_t mode;

static bb_wal_writer_t start(void) {
    sim = &live;
    memset(sim, 0, sizeof(*sim));
    bb_wal_writer_cfg_t cfg = {
        .dir = "/sim", .mode = mode, .sync_ms = 60000,
        .ring_epoch = 17, .max_seg_bytes = 8192, .start_seg_id = 1
    };
    bb_wal_writer_t w;
    assert(bb_wal_writer_init(&w, &cfg) == 0);
    return w;
}

/* Independent oracle from the bytes persisted at completed syncs.
 * Comparing all returned telemetry byte-for-byte also catches CRC-valid
 * records from the wrong slot, including the unacknowledged suffix. */
static void check_image(size_t durable) {
    bb_recover_summary_t r;
    bb_record_t got[EVENTS];
    size_t n;
    assert(bb_recover_dir("/sim", BB_RECOVER_CRASH_TOLERANT, true, &r, NULL, 0, NULL) == 0);
    assert(r.exit_code == 0 || r.exit_code == 2);
    if (r.discarded_tail_bytes) ++discarded;
    unsigned writes = sim->writes, truncates = sim->truncates;
    assert(bb_recover_dir("/sim", BB_RECOVER_CRASH_TOLERANT, true, &r, NULL, 0, NULL) == 0);
    assert(sim->writes == writes && sim->truncates == truncates);
    assert(bb_recover_dir("/sim", BB_RECOVER_STRICT, false, &r, got, EVENTS, &n) == 0);
    assert(r.exit_code == 0 || r.exit_code == 2);
    assert(!r.crc_errors && !r.zero_holes && !r.dup_seqs && !r.seq_gaps);
    assert(n >= durable && n == r.valid_records && n == r.unique_telemetry_records);
    assert(memcmp(got, events, n * sizeof(*got)) == 0);
    ++cases;
}

static void boundary(void) {
    ++boundaries;
    size_t durable = 0;
    int last = -1;
    for (int i = 0; i < SIM_FILES; ++i) {
        sim_file *f = &live.files[i];
        if (!f->live.exists) continue;
        if (last >= 0) {
            sim_file *prev = &live.files[last];
            assert(prev->stable.exists && prev->stable.len == prev->live.len);
            assert(!memcmp(prev->stable.bytes, prev->live.bytes, prev->live.len));
        }
        last = i;
        if (f->live.len) assert(f->stable.exists);
        for (size_t off = 64; off + 64 <= f->stable.len; off += 64) {
            bb_record_t rec;
            memcpy(&rec, f->stable.bytes + off, 64);
            if (rec.event_type != BB_EVT_PAD) {
                assert(durable < EVENTS && !memcmp(&rec, &events[durable], 64));
                ++durable;
            }
        }
    }
    sim = &crashed;
    for (unsigned k = 0; k < 8; ++k) {
        sim_crash(sim, &live, 0x79b31u * boundaries + k, k & 2, k & 1);
        if (last >= 0 && !sim->files[last].live.exists) ++vanished;
        if ((k & 2) && last >= 0 && sim->files[last].live.len &&
            memcmp(sim->files[last].live.bytes, live.files[last].live.bytes,
                   sim->files[last].live.len)) ++tears;
        check_image(durable);
    }
    /* Also inject a nonzero corruption beyond the durable prefix. */
    if (last >= 0) {
        sim_file *f = &live.files[last];
        if (f->live.len >= f->stable.len + 64 && f->live.len >= 128) {
            crashed = live;
            crashed.boundary = NULL;
            crashed.files[last].live.bytes[f->live.len - 1] ^= 1;
            check_image(durable);
        }
    }
    sim = &live;
}

static void sweep(void) {
    bb_wal_writer_t w = start();
    boundaries = cases = discarded = vanished = tears = 0;
    sim->boundary = boundary;
    assert(bb_wal_writer_open_next_seg(&w, 17, 0) == 0);
    size_t total = 0, ack;
    for (size_t i = 0; i < EVENTS; i += 30) {
        assert(bb_wal_writer_append_batch(&w, events+i, 30, &ack, NULL) == 0);
        total += ack;
        if (i == 60 || i == 180) {
            assert(bb_wal_writer_sync_if_needed(&w, true, &ack) == 0);
            total += ack;
        }
    }
    assert(bb_wal_writer_seal_current(&w, &ack) == 0);
    assert(total + ack == EVENTS && w.seg_id == 3);
    assert(w.synced_records == EVENTS && w.commit_hist.count == EVENTS);
    assert(w.write_ret_hist.count == EVENTS && w.seal_hist.count == 3);
    assert(vanished && discarded && tears);
    if (mode == BB_DUR_ODIRECT) assert(w.pad_records > 0);
    printf("mode=%d boundaries=%u images=%u repairs=%u vanished=%u torn=%u\n",
           mode, boundaries, cases, discarded, vanished, tears);
    bb_wal_writer_destroy(&w);
}

static void open_first(bb_wal_writer_t *w) {
    *w = start();
    assert(bb_wal_writer_open_next_seg(w, 17, 0) == 0);
}

static void faults(void) {
    bb_wal_writer_t w;
    size_t ack;
    const int errors[] = { ENOSPC, EIO };
    for (int i = 0; i < 2; ++i) {
        open_first(&w);
        sim->write_error = errors[i];
        assert(bb_wal_writer_append_batch(&w, events, 63, &ack, NULL) == -1);
        assert(errno == errors[i] && !ack && !w.synced_records);
        bb_wal_writer_destroy(&w);
    }

    open_first(&w);
    sim->write_error = EINTR;
    sim->short_write = 512;
    int rc = bb_wal_writer_append_batch(&w, events, 63, &ack, NULL);
    if (mode == BB_DUR_ODIRECT) {
        /* The short prefix leaves an unaligned continuation. Fail closed. */
        assert(rc == -1 && errno == EINVAL && !ack && !w.synced_records);
    } else {
        assert(rc == 0 && ack == 63);
        assert(!memcmp(sim->files[0].live.bytes + 64, events, 63 * 64));
    }
    bb_wal_writer_destroy(&w);

    open_first(&w);
    sim->write_error = sim->sync_error = EINTR;
    assert(bb_wal_writer_append_batch(&w, events, 63, &ack, NULL) == 0 && ack == 63);
    assert(bb_wal_writer_seal_current(&w, NULL) == 0 && w.synced_records == 63);
    assert(sim->syncs >= 2);
    bb_wal_writer_destroy(&w);

    open_first(&w);
    sim->sync_error = EIO;
    rc = bb_wal_writer_append_batch(&w, events, 63, &ack, NULL);
    if (mode == BB_DUR_FDATASYNC_BATCH) {
        assert(!rc && ack == 63 && w.committed_records == 0);
        w.last_sync_mono_ns = 0;
        w.sync_ms = 1;
        assert(bb_wal_writer_sync_if_needed(&w, false, NULL) == -1);
        assert(w.unsynced_count == 63 && !w.commit_hist.count);
    } else if (mode == BB_DUR_NONE) {
        assert(!rc && ack == 63 && w.committed_records == 63);
        assert(bb_wal_writer_open_next_seg(&w, 17, 63) == -1);
    } else {
        assert(rc == -1 && !ack);
    }
    assert(errno == EIO && !w.synced_records && !w.last_synced_seq);
    assert(w.written_records == 63 && w.seg_id == 1 && !sim->files[1].live.exists);
    if (mode != BB_DUR_NONE) assert(!w.committed_records);
    bb_wal_writer_destroy(&w);

    w = start();
    sim->dir_error = EIO;
    assert(bb_wal_writer_open_next_seg(&w, 17, 0) == -1 && errno == EIO);
    assert(!sim->files[0].stable.exists && sim->writes == 0);
    bb_wal_writer_destroy(&w);

    w = start();
    sim->dir_error = EINTR;
    assert(bb_wal_writer_open_next_seg(&w, 17, 0) == 0 && sim->dir_syncs == 2);
    assert(bb_wal_writer_append_batch(&w, events, 63, &ack, NULL) == 0);
    assert(bb_wal_writer_switch_epoch(&w, 18, NULL) == 0);
    assert(!w.last_synced_seq && !w.last_written_seq);
    assert(bb_wal_writer_append_batch(&w, events, 3, &ack, NULL) == 0);
    assert(bb_wal_writer_seal_current(&w, NULL) == 0);
    assert(w.last_synced_seq == 3 && w.synced_records == 66);
    sim->sync_error = EIO;
    assert(bb_seal_existing_last_segment("/sim", 2) == -1 && errno == EIO);
    bb_wal_writer_destroy(&w);
}

/* The prior durable segment must survive every failed replacement attempt.
 * In particular a successful directory sync alone is insufficient. */
static void retention(void) {
    enum { CREATE, DIRECTORY, WRITE, SYNC, EMPTY, SUCCESS };
    for (int trial = CREATE; trial <= SUCCESS; ++trial) {
        bb_wal_writer_t w;
        open_first(&w);
        w.max_segments = 1;
        assert(bb_wal_writer_append_batch(&w, events, 63, NULL, NULL) == 0);
        assert(bb_wal_writer_seal_current(&w, NULL) == 0);
        sim_file *old = &sim->files[0];
        assert(old->stable.exists && old->stable.len == 4096);
        if (trial == CREATE) sim->create_error = ENOSPC;
        if (trial == DIRECTORY) sim->dir_error = EIO;
        int rc = bb_wal_writer_open_next_seg(&w, 17, 63);
        if (trial == CREATE || trial == DIRECTORY) {
            assert(rc == -1 && errno == (trial == CREATE ? ENOSPC : EIO));
        } else {
            assert(!rc && old->stable.exists && old->live.exists);
            if (trial == WRITE) sim->write_error = ENOSPC;
            if (trial == SYNC) sim->sync_error = EIO;
            if (trial != EMPTY)
                rc = bb_wal_writer_append_batch(&w, events + 63, 63, NULL, NULL);
            if (!rc && (mode == BB_DUR_NONE || mode == BB_DUR_FDATASYNC_BATCH))
                assert(old->stable.exists && old->live.exists);
            if (!rc && mode == BB_DUR_FDATASYNC_BATCH && trial != EMPTY)
                rc = bb_wal_writer_sync_if_needed(&w, true, NULL);
            if (!rc) rc = bb_wal_writer_seal_current(&w, NULL);
            if (trial == WRITE || trial == SYNC)
                assert(rc == -1 && errno == (trial == WRITE ? ENOSPC : EIO));
            else assert(rc == 0);
        }
        if (trial != SUCCESS) {
            assert(old->stable.exists && old->live.exists);
            assert(!memcmp(old->stable.bytes + 64, events, 63 * 64));
        } else {
            assert(!old->stable.exists && !old->live.exists);
            assert(sim->files[1].stable.exists && sim->files[1].stable.len == 4096);
            assert(!memcmp(sim->files[1].stable.bytes + 64, events + 63, 63 * 64));
        }
        bb_wal_writer_destroy(&w);
    }
}

static void backup_retry(void) {
    const char *name = "/sim/bb_seg_000001.wal";
    const char *backup = "/sim/bb_seg_000001.wal.discarded";
    for (int fault = 0; fault < 4; ++fault) {
        sim = &live;
        memset(sim, 0, sizeof(*sim));
        int seg = bb_io->open(name, O_CREAT | O_WRONLY, 0600);
        int prior = bb_io->open(backup, O_CREAT | O_WRONLY, 0600);
        assert(seg >= 0 && prior >= 0);
        assert(!bb_write_all(seg, "tail", 4) && !bb_write_all(prior, "prior", 5));
        assert(!bb_io->close(seg) && !bb_io->close(prior));
        if (fault == 0) sim->create_error = ENOSPC;
        if (fault == 1) sim->write_error = EIO;
        if (fault == 2) sim->sync_error = EIO;
        if (fault == 3) sim->dir_error = EIO;
        bb_recover_summary_t r;
        assert(bb_recover_dir("/sim", BB_RECOVER_CRASH_TOLERANT, true, &r, NULL, 0, NULL) == -1);
        assert(!sim->truncates && sim->files[seg].live.len == 4);
        assert(!memcmp(sim->files[seg].live.bytes, "tail", 4));
        assert(!memcmp(sim->files[prior].live.bytes, "prior", 5));
        assert(!bb_recover_dir("/sim", BB_RECOVER_CRASH_TOLERANT, true, &r, NULL, 0, NULL));
        assert(sim->truncates == 1 && !sim->files[seg].stable.len);
        image *saved = &sim->files[fault ? 3 : 2].stable;
        assert(saved->exists && saved->len == 4 && !memcmp(saved->bytes, "tail", 4));
        assert(!memcmp(sim->files[prior].live.bytes, "prior", 5));
    }
}

int main(void) {
    bb_crc32c_init();
    bb_io = &sim_ops;
    for (unsigned i = 0; i < EVENTS; ++i) {
        bb_record_t *r = &events[i];
        r->magic = BB_REC_MAGIC;
        r->event_type = BB_EVT_TELEM;
        r->seq = i + 1;
        r->ts_mono_ns = i + 1;
        r->crc32c = bb_crc32c(r, 60);
    }
    for (mode = BB_DUR_NONE; mode <= BB_DUR_ODIRECT; ++mode) {
        sweep();
        faults();
        retention();
    }
    backup_retry();
    puts("PASS: 24 retention cases and 4 failed-backup retries");
    bb_io = &bb_posix_io;
    puts("PASS: crashsim (4 modes, 4096 B pages, 512 B sectors, injected I/O faults)");
    return 0;
}
