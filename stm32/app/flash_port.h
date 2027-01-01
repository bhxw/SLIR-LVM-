/* Flash access abstraction for the 4 x 1 KiB script slots.
 *
 * The script store logic in script_store.c is *hardware independent*: it only
 * talks to flash through this port so the very same object file can be compiled
 * for the STM32 target and for the MinGW host power-loss test binary.
 *
 * Firmware backend : app/flash_port_stm32.c (HAL_FLASHEx_Erase / HAL_FLASH_Program)
 * Host backend     : tests_host/mock_flash.c   (64 KiB byte array)
 */
#ifndef FLASH_PORT_H
#define FLASH_PORT_H

#include <stddef.h>
#include <stdint.h>

typedef struct {
    /* Copy len bytes from flash address addr into dst. Returns 0 on success. */
    int (*read)(uint32_t addr, uint8_t *dst, size_t len);

    /* Erase the single 1 KiB page that contains addr. Returns 0 on success. */
    int (*erase_page)(uint32_t addr);

    /* Program halfwords: writes halfword_count * 2 bytes from src to addr.
     * addr must be halfword aligned. Only programmed bits may go 1 -> 0; the
     * backend MUST fail (return non-zero, like a real PGERR) when the write
     * would require a 0 -> 1 transition. Returns 0 on success. */
    int (*program_halfwords)(uint32_t addr, const uint8_t *src, size_t halfword_count);

    /* Read-only memory map (execute-in-place) for validation without copying.
     * Returns NULL when the backend cannot map addr. */
    const uint8_t *(*map)(uint32_t addr);
} flash_port_t;

/* Bind the backend used by all subsequent script_store calls.
 * Returns 0 on success, -1 when port or a mandatory callback is NULL. */
int flash_port_bind(const flash_port_t *port);

/* Currently bound port (NULL before the first successful bind). */
const flash_port_t *flash_port_current(void);

#endif /* FLASH_PORT_H */
