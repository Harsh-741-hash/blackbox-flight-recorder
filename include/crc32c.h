#ifndef BB_CRC32C_H
#define BB_CRC32C_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "bb_config.h"

/* Standard Castagnoli polynomial (0x1EDC6F41 normal / 0x82F63B78 reflected).
 * Known-answer test: bb_crc32c("123456789", 9) == 0xE3069283u. */

/* Build the tables and detect the ARMv8 instruction. Safe to call twice or from any thread. */
void bb_crc32c_init(void);

/* Choose the implementation. AUTO uses hardware when AT_HWCAP reports HWCAP_CRC32.
 * Returns 0, or -1 if BB_CRC_HW is requested on a CPU without it. */
int bb_crc32c_set_mode(bb_crc_mode_t mode);

bb_crc_mode_t bb_crc32c_get_mode(void);
bool bb_crc32c_hw_available(void);

/* CRC-32C with the current mode. The first call initializes it. */
uint32_t bb_crc32c(const void *data, size_t len);
uint32_t bb_crc32c_update(uint32_t prev_crc, const void *data, size_t len);

/* Software version, slice-by-8. */
uint32_t bb_crc32c_sw(const void *data, size_t len);
uint32_t bb_crc32c_sw_update(uint32_t prev_crc, const void *data, size_t len);

/* Hardware version. Falls back to software when the CPU lacks the instruction. */
uint32_t bb_crc32c_hw(const void *data, size_t len);
uint32_t bb_crc32c_hw_update(uint32_t prev_crc, const void *data, size_t len);

#endif /* BB_CRC32C_H */
