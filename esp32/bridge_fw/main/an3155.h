/* AN3155 (STM32 ROM bootloader) flash programmer for the ESP32-S3 bridge.
 *
 * SAFETY RED LINE - read before touching this file:
 *   * This module may only ever emit the AN3155 commands in AN_CMD_* below.
 *     Every command byte goes through an3155_send_cmd(), which hard-rejects
 *     anything outside that whitelist.
 *   * Protection / unlock opcodes are permanently forbidden; no code path (and
 *     no comment) in this project references them, and the static audit
 *     (esp32/selfcheck_static.py) asserts their absence.
 *   * The erase range is clamped to pages 0..APP_LAST_PAGE (0..59).  Pages
 *     60..63 hold the STM32 script slots and must never be erased.
 *   * This module never touches the ESP32's own flash and never opens a COM
 *     port: it only drives UART1/UART2 + BOOT0/NRST GPIO lines.
 */
#ifndef TRUSTLOGIC_AN3155_H
#define TRUSTLOGIC_AN3155_H

#include <stdbool.h>
#include <stdint.h>

/* Flash result status codes written into BrFlashResult.status (0 == success).
 * Values 1..15 are ESP32-local and documented in esp32/README_BUILD.md. */
enum {
    AN_OK = 0,
    AN_ERR_ARG = 1,
    AN_ERR_UART = 2,
    AN_ERR_SYNC = 3,
    AN_ERR_GET = 4,
    AN_ERR_PID = 5,
    AN_ERR_READ_PROTECTED = 6,
    AN_ERR_ERASE = 7,
    AN_ERR_WRITE = 8,
    AN_ERR_VERIFY = 9,
    AN_ERR_BOOT_CHECK = 10,
    AN_ERR_NACK = 11,
    AN_ERR_TIMEOUT = 12,
    AN_ERR_FORBIDDEN = 13,
    AN_ERR_SIZE = 14,
    AN_ERR_ROLLBACK = 15,
};

typedef struct {
    int uart_num;      /* UART1 (STM32-A) or UART2 (STM32-B) */
    int boot0_gpio;    /* push-pull output */
    int nrst_gpio;     /* open-drain output */
    uint32_t app_baud; /* 460800 when the STM32 application runs */
    uint32_t isp_baud; /* 115200 8E1 for the ROM bootloader */
    /* Filled by an3155_flash_image() during the handshake. */
    uint8_t support[16];
    int support_len;
    bool has_extended_erase;
    uint16_t pid;
    uint8_t bl_version;
} an3155_port_t;

typedef struct {
    uint8_t status;      /* AN_* */
    uint8_t stage_done;  /* BR_STAGE_* of the last completed stage */
    uint8_t pid_hi;
    uint8_t pid_lo;
    uint8_t bl_version;
    bool read_protected;
    bool used_extended_erase;
    uint32_t sync_ms;
    uint32_t erase_ms;
    uint32_t write_ms;
    uint32_t verify_ms;
    uint32_t boot_check_ms;
} an3155_result_t;

/* stage: BR_STAGE_*, pct: 0..100, elapsed_ms: since flash start. */
typedef void (*an3155_progress_cb_t)(uint8_t stage, uint8_t pct, uint32_t elapsed_ms,
                                     void *user);

/* Returns AN_OK (0) if the freshly booted STM32 application produced a valid
 * MSG_PONG or MSG_TELEMETRY frame within timeout_ms. */
typedef int (*an3155_boot_probe_t)(int uart_num, uint32_t timeout_ms, uint32_t *elapsed_ms,
                                   void *user);

/* Configure BOOT0/NRST as outputs (BOOT0 low, NRST released). Call once. */
int an3155_gpio_init(an3155_port_t *port);

/* Full trusted flash sequence: ISP sync -> GET/GID/RDP precheck -> page erase
 * (0..min(59, ceil(size/1024)-1)) -> write -> full read-back verify -> reset and
 * boot check.  Always leaves the link in application mode (460800 8N1, BOOT0=0)
 * even on failure.  Returns AN_* (also copied into res->status). */
int an3155_flash_image(an3155_port_t *port, const uint8_t *image, uint32_t size,
                       bool skip_boot_check, an3155_boot_probe_t probe, void *probe_user,
                       an3155_result_t *res, an3155_progress_cb_t cb, void *cb_user);

/* Restore UART to application mode (460800 8N1) and release BOOT0/NRST. */
void an3155_restore_app_mode(an3155_port_t *port);

#endif /* TRUSTLOGIC_AN3155_H */
