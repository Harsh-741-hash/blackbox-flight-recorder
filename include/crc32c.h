#ifndef BB_CRC32C_H
#define BB_CRC32C_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "bb_config.h"

/* Standard Castagnoli polynomial (0x1EDC6F41 normal / 0x82F63B78 reflected).
 * Known-answer test: bb_crc32c("123456789", 9) == 0xE3069283u. */

/* Initialize tables and detect ARMv8 CRC-32C capability (idempotent, thread-safe). */
void bb_crc32c_init(void);

/* Configure runtime dispatch mode (AUTO selects HW when AT_HWCAP reports HWCAP_CRC32).
 * Returns 0 on success, -1 if BB_CRC_HW is requested on a CPU without hardware CRC-32C. */
int bb_crc32c_set_mode(bb_crc_mode_t mode);

/* Query active dispatch mode and hardware support. */
bb_crc_mode_t bb_crc32c_get_mode(void);
bool bb_crc32c_hw_available(void);

/* Compute CRC-32C using the currently active mode (auto-initializes on first call). */
uint32_t bb_crc32c(const void *data, size_t len);
uint32_t bb_crc32c_update(uint32_t prev_crc, const void *data, size_t len);

/* Explicit software slice-by-8 implementation. */
uint32_t bb_crc32c_sw(const void *data, size_t len);
uint32_t bb_crc32c_sw_update(uint32_t prev_crc, const void *data, size_t len);

/* Explicit ARMv8 hardware implementation (returns SW result on non-aarch64 or no HWCAP). */
uint32_t bb_crc32c_hw(const void *data, size_t len);
uint32_t bb_crc32c_hw_update(uint32_t prev_crc, const void *data, size_t len);

#endif /* BB_CRC32C_H */
