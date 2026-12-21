#ifndef BB_SIMFS_H
#define BB_SIMFS_H
#include "wal_io.h"

/* Small single-directory fixture. One open handle per file. */
enum { SIM_FILES = 8, SIM_BYTES = 3 * 4096 };
typedef struct {
    bool exists;
    size_t len;
    unsigned char bytes[SIM_BYTES];
} image;
typedef struct {
    char path[128];
    image live, stable;
    size_t pos;
    bool direct;
} sim_file;
typedef struct {
    sim_file files[SIM_FILES];
    void (*boundary)(void);
    int create_error, write_error, sync_error, dir_error;
    size_t short_write;
    unsigned writes, syncs, dir_syncs, truncates;
} simfs;

extern simfs *sim;
extern const bb_io_ops sim_ops;
void sim_crash(simfs *dst, const simfs *src, uint32_t seed, bool tear, bool keep_entries);
#endif
