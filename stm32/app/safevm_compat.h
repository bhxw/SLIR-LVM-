/* Single place where the frozen ABI header is pulled in.
 *
 * STM32Cube's CMSIS device header and safevm_abi.h both define FLASH_BASE and
 * FLASH_PAGE_SIZE (same numeric values, different token spelling). Including
 * the vendor header first and clearing those two macros keeps -Werror builds
 * clean without touching the read-only generated ABI header.
 */
#ifndef APP_SAFEVM_COMPAT_H
#define APP_SAFEVM_COMPAT_H

#if defined(STM32F103xB) || defined(USE_HAL_DRIVER)
#include "stm32f1xx_hal.h"
#endif

#ifdef FLASH_BASE
#undef FLASH_BASE
#endif
#ifdef FLASH_PAGE_SIZE
#undef FLASH_PAGE_SIZE
#endif

#include "safevm_abi.h"

#endif /* APP_SAFEVM_COMPAT_H */
