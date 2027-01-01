/* STM32F1 HAL flash backend for the script store (pages 60..63).
 *
 * Every write is halfword granular and only allowed to clear bits (1 -> 0),
 * which is exactly what the FLASH controller enforces (PGERR otherwise).
 */
#include <string.h>

#include "stm32f1xx_hal.h"

#include "flash_port.h"
#include "safevm_compat.h"

static uint32_t s_page_err;

static int stm32_flash_read(uint32_t addr, uint8_t *dst, size_t len) {
    if (dst == 0) return -1;
    memcpy(dst, (const void *)addr, len);
    return 0;
}

static int stm32_flash_erase_page(uint32_t addr) {
    FLASH_EraseInitTypeDef erase;
    HAL_StatusTypeDef rc;

    if (addr < SCRIPT_PAGE_ADDR_0 || addr >= SCRIPT_PAGE_ADDR_0 + SCRIPT_NUM_PAGES * SCRIPT_PAGE_SIZE) {
        return -1; /* never erase anything outside the 4 script slots */
    }
    HAL_FLASH_Unlock();
    __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_PGERR | FLASH_FLAG_WRPERR);
    erase.TypeErase = FLASH_TYPEERASE_PAGES;
    erase.PageAddress = addr;
    erase.NbPages = 1;
    s_page_err = 0xFFFFFFFFu;
    rc = HAL_FLASHEx_Erase(&erase, &s_page_err);
    HAL_FLASH_Lock();
    if (rc != HAL_OK || s_page_err != 0xFFFFFFFFu) return -1;
    return 0;
}

static int stm32_flash_program(uint32_t addr, const uint8_t *src, size_t halfwords) {
    int rc = 0;
    if (src == 0 || (addr & 1u) != 0u) return -1;

    HAL_FLASH_Unlock();
    __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_PGERR | FLASH_FLAG_WRPERR);
    for (size_t i = 0; i < halfwords; i++) {
        uint32_t a = addr + (uint32_t)(2u * i);
        uint16_t want = (uint16_t)((uint16_t)src[2 * i] | ((uint16_t)src[2 * i + 1] << 8));
        uint16_t cur = *(volatile uint16_t *)a;
        if ((uint16_t)(cur & want) != want) { /* would need 0 -> 1: PGERR */
            rc = -2;
            break;
        }
        if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_HALFWORD, a, (uint64_t)want) != HAL_OK) {
            rc = -1;
            break;
        }
        if (*(volatile uint16_t *)a != want) {
            rc = -3;
            break;
        }
    }
    HAL_FLASH_Lock();
    return rc;
}

static const uint8_t *stm32_flash_map(uint32_t addr) {
    return (const uint8_t *)addr;
}

static const flash_port_t s_port = {stm32_flash_read, stm32_flash_erase_page,
                                    stm32_flash_program, stm32_flash_map};

const flash_port_t *stm32_flash_port(void) { return &s_port; }
