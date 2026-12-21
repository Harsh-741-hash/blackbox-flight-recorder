#include "simfs.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

simfs *sim;
enum { DIR_FD = SIM_FILES };

static void checkpoint(void) {
    if (sim->boundary) sim->boundary();
}

static int fail_once(int *err) {
    errno = *err;
    *err = 0;
    return -1;
}

static int make_dir(const char *path, mode_t mode) {
    (void)path;
    (void)mode;
    return 0;
}

static int sim_open(const char *path, int flags, mode_t mode) {
    (void)mode;
    if (flags & O_DIRECTORY) return DIR_FD;
    int i;
    for (i = 0; i < SIM_FILES; ++i) {
        if (!sim->files[i].path[0] || !strcmp(path, sim->files[i].path)) break;
    }
    assert(i < SIM_FILES);
    sim_file *f = &sim->files[i];
    if (!f->live.exists && !(flags & O_CREAT)) {
        errno = ENOENT;
        return -1;
    }
    if (f->live.exists && (flags & O_EXCL)) {
        errno = EEXIST;
        return -1;
    }
    bool create = !f->live.exists;
    if (create && sim->create_error) return fail_once(&sim->create_error);
    if (create || (flags & O_TRUNC)) {
        assert(strlen(path) < sizeof(f->path));
        strcpy(f->path, path);
        memset(&f->live, 0, sizeof(f->live));
        f->live.exists = true;
    }
    f->pos = 0;
    f->direct = flags & O_DIRECT;
    if (create || (flags & O_TRUNC)) checkpoint();
    return i;
}

static int sim_close(int fd) {
    (void)fd;
    return 0;
}

static int sim_list(const char *dir, bb_seg_entry_t **out, size_t *count) {
    (void)dir;
    *out = calloc(SIM_FILES, sizeof(**out));
    if (!*out) return -1;
    *count = 0;
    for (int i = 0; i < SIM_FILES; ++i) {
        sim_file *f = &sim->files[i];
        uint32_t id;
        if (!f->live.exists || !bb_parse_seg_filename(strrchr(f->path, '/') + 1, &id)) continue;
        size_t j = (*count)++;
        while (j && (*out)[j-1].segment_id > id) {
            (*out)[j] = (*out)[j-1];
            --j;
        }
        (*out)[j].segment_id = id;
        strcpy((*out)[j].path, f->path);
    }
    return 0;
}

static int sim_stat(int fd, struct stat *st) {
    memset(st, 0, sizeof(*st));
    st->st_size = sim->files[fd].live.len;
    return 0;
}

static ssize_t sim_read(int fd, void *buf, size_t n) {
    sim_file *f = &sim->files[fd];
    if (f->pos >= f->live.len) return 0;
    if (n > f->live.len - f->pos) n = f->live.len - f->pos;
    memcpy(buf, f->live.bytes + f->pos, n);
    f->pos += n;
    return n;
}

static ssize_t sim_pwrite(int fd, const void *buf, size_t n, off_t off) {
    sim_file *f = &sim->files[fd];
    ++sim->writes;
    if (sim->write_error) return fail_once(&sim->write_error);
    if (f->direct && ((uintptr_t)buf % 4096 || off % 4096 || n % 4096)) {
        errno = EINVAL;
        return -1;
    }
    if (sim->short_write && sim->short_write < n) {
        n = sim->short_write;
        sim->short_write = 0;
    }
    assert(off >= 0 && (size_t)off + n <= SIM_BYTES);
    memcpy(f->live.bytes + off, buf, n);
    if ((size_t)off + n > f->live.len) f->live.len = off + n;
    checkpoint();
    return n;
}

static ssize_t sim_write(int fd, const void *buf, size_t n) {
    sim_file *f = &sim->files[fd];
    ssize_t ret = sim_pwrite(fd, buf, n, f->pos);
    if (ret > 0) f->pos += ret;
    return ret;
}

static int sim_truncate(int fd, off_t len) {
    image *im = &sim->files[fd].live;
    assert(len >= 0 && (size_t)len <= SIM_BYTES);
    if ((size_t)len < im->len) memset(im->bytes + len, 0, im->len - len);
    im->len = len;
    ++sim->truncates;
    checkpoint();
    return 0;
}

static int sim_unlink(const char *path) {
    for (int i = 0; i < SIM_FILES; ++i) {
        sim_file *f = &sim->files[i];
        if (f->live.exists && !strcmp(f->path, path)) {
            f->live.exists = false;
            checkpoint();
            return 0;
        }
    }
    errno = ENOENT;
    return -1;
}

static int sim_sync(int fd) {
    if (fd == DIR_FD) {
        ++sim->dir_syncs;
        if (sim->dir_error) return fail_once(&sim->dir_error);
        for (int i = 0; i < SIM_FILES; ++i)
            sim->files[i].stable.exists = sim->files[i].live.exists;
    } else {
        ++sim->syncs;
        if (sim->sync_error) return fail_once(&sim->sync_error);
        sim_file *f = &sim->files[fd];
        bool linked = f->stable.exists;
        f->stable = f->live;
        f->stable.exists = linked;
    }
    checkpoint();
    return 0;
}

const bb_io_ops sim_ops = {
    .open = sim_open, .write = sim_write, .pwrite = sim_pwrite,
    .read = sim_read, .fstat = sim_stat, .fdatasync = sim_sync,
    .fsync = sim_sync, .ftruncate = sim_truncate, .close = sim_close,
    .unlink = sim_unlink, .mkdir = make_dir, .list = sim_list
};

static uint32_t draw(uint32_t *seed) {
    *seed ^= *seed << 13;
    *seed ^= *seed >> 17;
    *seed ^= *seed << 5;
    return *seed;
}

/* Appends only. A persisted later page can expose holes. A torn page
 * overlays some new sectors on the previously durable page. */
void sim_crash(simfs *dst, const simfs *src, uint32_t seed, bool tear, bool keep_entries) {
    *dst = *src;
    dst->boundary = NULL;
    for (int i = 0; i < SIM_FILES; ++i) {
        const sim_file *f = &src->files[i];
        image *out = &dst->files[i].live;
        *out = f->stable;
        if (keep_entries) out->exists = f->live.exists;
        for (size_t p = 0; p < f->live.len; p += 4096) {
            size_t end = p + 4096;
            if (end > f->live.len) end = f->live.len;
            if (end <= f->stable.len) continue;
            size_t n = 4096;
            if (tear) {
                n = 512 * (1 + draw(&seed) % 7);
                tear = false;
            } else if (!(draw(&seed) & 1)) continue;
            memcpy(out->bytes + p, f->live.bytes + p, n);
            out->len = end;
        }
        dst->files[i].stable = *out;
    }
}
