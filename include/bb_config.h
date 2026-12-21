#ifndef BB_CONFIG_H
#define BB_CONFIG_H

#include <stdint.h>

/* Durability modes */
typedef enum {
    BB_DUR_NONE            = 0,
    BB_DUR_FDATASYNC_BATCH = 1,
    BB_DUR_FSYNC_EVERY     = 2,
    BB_DUR_ODIRECT         = 3,
    BB_DUR_NAIVE           = 4  /* Deliberately weak reference baseline */
} bb_durability_mode_t;

/* CRC-32C implementation selection */
typedef enum {
    BB_CRC_AUTO = 0,
    BB_CRC_SW   = 1,
    BB_CRC_HW   = 2
} bb_crc_mode_t;

/* Recovery scan modes */
typedef enum {
    BB_RECOVER_STRICT         = 0,
    BB_RECOVER_CRASH_TOLERANT = 1
} bb_recover_mode_t;

/* Recovery exit codes */
enum {
    BB_EXIT_CLEAN   = 0,
    BB_EXIT_IO_ERR  = 1,
    BB_EXIT_WARN    = 2,
    BB_EXIT_CORRUPT = 3
};

/* Default runtime parameters */
#define BB_DEFAULT_SYNC_MS     100u
#define BB_DEFAULT_BATCH_SIZE  64u
#define BB_DEFAULT_MAX_SEGS    16u
#define BB_DEFAULT_RATE_EVPS   10000u

#endif /* BB_CONFIG_H */
