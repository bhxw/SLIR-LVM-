/* MinGW host mock of the STM32F103 flash pages used by the script store.
 *
 * - 64 KiB byte array, starts erased (0xFF).
 * - Halfword programming only allows 1 -> 0 transitions; a write that would
 *   need a 0 -> 1 transition is refused and counted as a PGERR, exactly like
 *   the real FLASH controller.
 * - Power-loss injection: mock_flash_power_cut_after(n) lets n flash
 *   operations (1 per page erase, 1 per programmed halfword) complete and then
 *   "cuts the power". Every following operation fails, but reads keep working
 *   and the flash content is preserved - that is the physical behaviour a
 *   reboot after a power cut sees.
 */
#ifndef MOCK_FLASH_H
#define MOCK_FLASH_H

#include <stdint.h>

#include "flash_port.h"

#define MOCK_FLASH_BASE 0x08000000u
#define MOCK_FLASH_SIZE 65536u

/* Fill with 0xFF, clear counters, remove any power cut. */
void mock_flash_reset(void);

/* The flash_port_t callbacks for script_store. */
const flash_port_t *mock_flash_port(void);

/* Allow n more flash operations, then "power is lost". 0 = instant cut. */
void mock_flash_power_cut_after(uint32_t n);
/* Restore power (flash contents and counters are kept). */
void mock_flash_power_restore(void);
/* 1 while powered, 0 after the injected cut happened. */
int mock_flash_powered(void);

uint32_t mock_flash_pgerr_count(void);
uint32_t mock_flash_erase_count(void);
uint32_t mock_flash_program_count(void);
void mock_flash_stats_reset(void);

/* Addresses of every page erase performed since the last reset (max 64). */
uint32_t mock_flash_erase_log_len(void);
uint32_t mock_flash_erase_log_at(uint32_t idx);

/* Direct access for test assertions / image setup. */
uint8_t *mock_flash_bytes(void);

#endif /* MOCK_FLASH_H */
