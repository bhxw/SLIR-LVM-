/* AN3155 STM32 ROM-bootloader programmer.
 *
 * See an3155.h for the safety contract. Short version:
 *   - only the whitelisted command bytes below can ever leave this file;
 *   - erase is clamped to pages 0..59 (APP_LAST_PAGE);
 *   - the link is always restored to application mode before returning.
 *
 * RDP/protection commands are permanently forbidden: there is no code path,
 * constant or comment in this project that emits or references them.
 */
#include "an3155.h"

#include <string.h>

#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "safevm_abi.h"

static const char *TAG = "an3155";

/* --- AN3155 wire constants ------------------------------------------------ */
#define AN_SYNC_BYTE 0x7Fu
#define AN_ACK_BYTE 0x79u
#define AN_NACK_BYTE 0x1Fu
#define AN_BUSY_BYTE 0x76u

/* Whitelisted commands only. These are the ONLY command bytes in the project. */
#define AN_CMD_GET 0x00u
#define AN_CMD_GVR 0x01u
#define AN_CMD_GID 0x02u
#define AN_CMD_READ_MEMORY 0x11u
#define AN_CMD_GO 0x21u
#define AN_CMD_WRITE_MEMORY 0x31u
#define AN_CMD_ERASE 0x43u
#define AN_CMD_EXTENDED_ERASE 0x44u

#define AN_EXPECTED_PID 0x0410u /* STM32F103 medium-density (C8T6 class) */
#define AN_WRITE_CHUNK 256u
#define AN_READ_CHUNK 256u
#define AN_ERASE_BATCH 32u /* erase commands carry at most 32 pages each */

#define AN_RETRY_SYNC 5
#define AN_TIMEOUT_SYNC_MS 500u
#define AN_TIMEOUT_ACK_MS 1500u
#define AN_TIMEOUT_WRITE_MS 2000u
#define AN_TIMEOUT_ERASE_MS 15000u
#define AN_TIMEOUT_READ_MS 2000u
#define AN_BOOT_CHECK_MS 10000u

static uint32_t an_now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

static inline void an_delay_ms(uint32_t ms)
{
    vTaskDelay(pdMS_TO_TICKS(ms));
}

static uint8_t an_xor(const uint8_t *data, size_t len)
{
    uint8_t x = 0;
    for (size_t i = 0; i < len; i++) {
        x ^= data[i];
    }
    return x;
}

/* ------------------------------------------------------------------------- */
/* Low level byte transport                                                  */
/* ------------------------------------------------------------------------- */

static int an_write(an3155_port_t *p, const uint8_t *data, size_t len)
{
    int n = uart_write_bytes((uart_port_t)p->uart_num, data, len);
    return (n == (int)len) ? AN_OK : AN_ERR_UART;
}

/* Read exactly `len` bytes, honouring a total deadline. */
static int an_read_exact(an3155_port_t *p, uint8_t *dst, uint32_t len, uint32_t timeout_ms)
{
    uint32_t got = 0;
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;

    while (got < len) {
        int64_t now = esp_timer_get_time();
        if (now >= deadline) {
            return AN_ERR_TIMEOUT;
        }
        uint32_t remain_ms = (uint32_t)((deadline - now) / 1000);
        if (remain_ms == 0u) {
            remain_ms = 1u;
        }
        int r = uart_read_bytes((uart_port_t)p->uart_num, dst + got, len - got,
                                pdMS_TO_TICKS(remain_ms));
        if (r > 0) {
            got += (uint32_t)r;
        }
    }
    return AN_OK;
}

/* Wait for ACK, skipping BUSY (0x76) bytes. */
static int an_wait_ack(an3155_port_t *p, uint32_t timeout_ms)
{
    int64_t deadline = esp_timer_get_time() + (int64_t)timeout_ms * 1000;
    uint32_t noise = 0;

    for (;;) {
        int64_t now = esp_timer_get_time();
        if (now >= deadline) {
            return AN_ERR_TIMEOUT;
        }
        uint32_t remain_ms = (uint32_t)((deadline - now) / 1000);
        if (remain_ms == 0u) {
            remain_ms = 1u;
        }
        uint8_t b = 0;
        int r = uart_read_bytes((uart_port_t)p->uart_num, &b, 1, pdMS_TO_TICKS(remain_ms));
        if (r != 1) {
            continue;
        }
        if (b == AN_ACK_BYTE) {
            return AN_OK;
        }
        if (b == AN_BUSY_BYTE) {
            continue; /* still working, keep waiting until the deadline */
        }
        if (b == AN_NACK_BYTE) {
            return AN_ERR_NACK;
        }
        /* Syncing byte or line noise; tolerate a bounded amount. */
        if (++noise > 64u) {
            return AN_ERR_NACK;
        }
    }
}

/* The ONLY place in this firmware that emits an AN3155 command byte.
 * Whitelist is hard-coded; anything else returns AN_ERR_FORBIDDEN. */
static int an3155_send_cmd(an3155_port_t *p, uint8_t cmd)
{
    switch (cmd) {
    case 0x00u: /* GET */
    case 0x01u: /* GVR */
    case 0x02u: /* GID */
    case 0x11u: /* READ MEMORY */
    case 0x21u: /* GO - whitelisted for completeness, never used by a path */
    case 0x31u: /* WRITE MEMORY */
    case 0x43u: /* ERASE */
    case 0x44u: /* EXTENDED ERASE */
        break;
    default:
        return AN_ERR_FORBIDDEN;
    }
    /* AN3155 command frame is [CMD, CMD ^ 0xFF] (2 bytes). */
    uint8_t pair[2] = { cmd, (uint8_t)(cmd ^ 0xFFu) };
    return an_write(p, pair, sizeof(pair));
}

static void an_set_isp_line(an3155_port_t *p)
{
    (void)uart_flush_input((uart_port_t)p->uart_num);
    (void)uart_set_word_length((uart_port_t)p->uart_num, UART_DATA_8_BITS);
    (void)uart_set_parity((uart_port_t)p->uart_num, UART_PARITY_EVEN);
    (void)uart_set_stop_bits((uart_port_t)p->uart_num, UART_STOP_BITS_1);
    (void)uart_set_baudrate((uart_port_t)p->uart_num, p->isp_baud);
    an_delay_ms(5);
}

void an3155_restore_app_mode(an3155_port_t *p)
{
    if (p == NULL) {
        return;
    }
    (void)uart_wait_tx_done((uart_port_t)p->uart_num, pdMS_TO_TICKS(200));
    gpio_set_level((gpio_num_t)p->boot0_gpio, 0);
    gpio_set_level((gpio_num_t)p->nrst_gpio, 1); /* open-drain released */
    (void)uart_flush_input((uart_port_t)p->uart_num);
    (void)uart_set_word_length((uart_port_t)p->uart_num, UART_DATA_8_BITS);
    (void)uart_set_parity((uart_port_t)p->uart_num, UART_PARITY_DISABLE);
    (void)uart_set_stop_bits((uart_port_t)p->uart_num, UART_STOP_BITS_1);
    (void)uart_set_baudrate((uart_port_t)p->uart_num, p->app_baud);
}

int an3155_gpio_init(an3155_port_t *p)
{
    if (p == NULL) {
        return AN_ERR_ARG;
    }
    gpio_config_t boot0 = {
        .pin_bit_mask = 1ULL << (uint32_t)p->boot0_gpio,
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    gpio_config_t nrst = {
        .pin_bit_mask = 1ULL << (uint32_t)p->nrst_gpio,
        .mode = GPIO_MODE_OUTPUT_OD,
        .pull_up_en = GPIO_PULLUP_ENABLE, /* open-drain needs a pull-up */
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    if (gpio_config(&boot0) != ESP_OK || gpio_config(&nrst) != ESP_OK) {
        return AN_ERR_UART;
    }
    gpio_set_level((gpio_num_t)p->boot0_gpio, 0);
    gpio_set_level((gpio_num_t)p->nrst_gpio, 1);
    return AN_OK;
}

/* ------------------------------------------------------------------------- */
/* AN3155 commands                                                           */
/* ------------------------------------------------------------------------- */

/* GET (0x00): read the supported-command bitmap (ACK, N, N+1 bytes, ACK). */
static int an_cmd_get(an3155_port_t *p)
{
    uint8_t tmp[32];
    uint8_t n = 0;

    if (an3155_send_cmd(p, AN_CMD_GET) != AN_OK) {
        return AN_ERR_UART;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    if (an_read_exact(p, &n, 1, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    uint32_t cnt = (uint32_t)n + 1u;
    if (cnt > sizeof(tmp)) {
        return AN_ERR_GET;
    }
    if (an_read_exact(p, tmp, cnt, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    memset(p->support, 0, sizeof(p->support));
    p->support_len = (int)((cnt > sizeof(p->support)) ? sizeof(p->support) : cnt);
    memcpy(p->support, tmp, (size_t)p->support_len);
    /* GET returns [bl_version, cmd0, cmd1, ...] command code list, not a bitmap. */
    p->has_extended_erase = false;
    for (uint32_t k = 1u; k < cnt; k++) {
        if (tmp[k] == AN_CMD_EXTENDED_ERASE) {
            p->has_extended_erase = true;
            break;
        }
    }
    return AN_OK;
}

/* GVR (0x01): UART bootloader returns 3 bytes (version + option1 + option2), then ACK. */
static int an_cmd_gvr(an3155_port_t *p)
{
    uint8_t gvr_buf[3] = {0, 0, 0};
    if (an3155_send_cmd(p, AN_CMD_GVR) != AN_OK) {
        return AN_ERR_UART;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    if (an_read_exact(p, gvr_buf, sizeof(gvr_buf), AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_GET;
    }
    p->bl_version = gvr_buf[0];
    return AN_OK;
}

/* GID (0x02): product id, ACK, N, N+1 bytes, ACK. PID is big-endian. */
static int an_cmd_gid(an3155_port_t *p)
{
    uint8_t tmp[8];
    uint8_t n = 0;

    if (an3155_send_cmd(p, AN_CMD_GID) != AN_OK) {
        return AN_ERR_UART;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_PID;
    }
    if (an_read_exact(p, &n, 1, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_PID;
    }
    uint32_t cnt = (uint32_t)n + 1u;
    if (cnt < 2u || cnt > sizeof(tmp)) {
        return AN_ERR_PID;
    }
    if (an_read_exact(p, tmp, cnt, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_PID;
    }
    if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
        return AN_ERR_PID;
    }
    p->pid = (uint16_t)(((uint16_t)tmp[0] << 8) | (uint16_t)tmp[1]);
    return AN_OK;
}

/* READ MEMORY (0x11). len must be <= AN_READ_CHUNK. */
static int an_cmd_read(an3155_port_t *p, uint32_t addr, uint8_t *dst, uint32_t len)
{
    uint8_t addr_frame[5];
    uint8_t len_frame[2];
    int rc;

    if (len == 0u || len > AN_READ_CHUNK) {
        return AN_ERR_ARG;
    }
    rc = an3155_send_cmd(p, AN_CMD_READ_MEMORY);
    if (rc != AN_OK) {
        return rc;
    }
    rc = an_wait_ack(p, AN_TIMEOUT_ACK_MS);
    if (rc != AN_OK) {
        return rc;
    }
    addr_frame[0] = (uint8_t)(addr >> 24);
    addr_frame[1] = (uint8_t)(addr >> 16);
    addr_frame[2] = (uint8_t)(addr >> 8);
    addr_frame[3] = (uint8_t)addr;
    addr_frame[4] = an_xor(addr_frame, 4);
    rc = an_write(p, addr_frame, sizeof(addr_frame));
    if (rc != AN_OK) {
        return rc;
    }
    rc = an_wait_ack(p, AN_TIMEOUT_ACK_MS);
    if (rc != AN_OK) {
        return rc;
    }
    /* Length frame: [N-1, (N-1) ^ 0xFF] then ACK, then N data bytes. */
    len_frame[0] = (uint8_t)(len - 1u);
    len_frame[1] = (uint8_t)((len - 1u) ^ 0xFFu);
    rc = an_write(p, len_frame, sizeof(len_frame));
    if (rc != AN_OK) {
        return rc;
    }
    rc = an_wait_ack(p, AN_TIMEOUT_ACK_MS);
    if (rc != AN_OK) {
        return rc;
    }
    return an_read_exact(p, dst, len, AN_TIMEOUT_READ_MS);
}

/* WRITE MEMORY (0x31). len must be 4-byte aligned and <= AN_WRITE_CHUNK. */
static int an_cmd_write(an3155_port_t *p, uint32_t addr, const uint8_t *data, uint32_t len)
{
    uint8_t addr_frame[5];
    uint8_t frame[1 + AN_WRITE_CHUNK + 1];
    int rc;

    if (len == 0u || len > AN_WRITE_CHUNK || (len & 3u) != 0u) {
        return AN_ERR_ARG;
    }
    rc = an3155_send_cmd(p, AN_CMD_WRITE_MEMORY);
    if (rc != AN_OK) {
        return rc;
    }
    rc = an_wait_ack(p, AN_TIMEOUT_ACK_MS);
    if (rc != AN_OK) {
        return rc;
    }
    addr_frame[0] = (uint8_t)(addr >> 24);
    addr_frame[1] = (uint8_t)(addr >> 16);
    addr_frame[2] = (uint8_t)(addr >> 8);
    addr_frame[3] = (uint8_t)addr;
    addr_frame[4] = an_xor(addr_frame, 4);
    rc = an_write(p, addr_frame, sizeof(addr_frame));
    if (rc != AN_OK) {
        return rc;
    }
    rc = an_wait_ack(p, AN_TIMEOUT_ACK_MS);
    if (rc != AN_OK) {
        return rc;
    }
    frame[0] = (uint8_t)(len - 1u);
    memcpy(&frame[1], data, len);
    frame[1 + len] = an_xor(frame, (size_t)len + 1u);
    rc = an_write(p, frame, (size_t)len + 2u);
    if (rc != AN_OK) {
        return rc;
    }
    return an_wait_ack(p, AN_TIMEOUT_WRITE_MS);
}

/* ERASE (0x43) / EXTENDED ERASE (0x44) of `count` pages starting at `first`. */
static int an_cmd_erase(an3155_port_t *p, uint32_t first, uint32_t count)
{
    uint8_t buf[2 + (AN_ERASE_BATCH * 2) + 1];
    uint8_t chk = 0;
    int rc;
    size_t off = 0;
    uint32_t last = first + count - 1u;

    if (count == 0u || count > AN_ERASE_BATCH) {
        return AN_ERR_ARG;
    }
    /* Hard safety clamp: never erase the script slots at pages 60..63. */
    if (first > (uint32_t)APP_LAST_PAGE || last > (uint32_t)APP_LAST_PAGE) {
        return AN_ERR_FORBIDDEN;
    }

    if (p->has_extended_erase) {
        rc = an3155_send_cmd(p, AN_CMD_EXTENDED_ERASE);
        if (rc != AN_OK) {
            return rc;
        }
        if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
            return AN_ERR_ERASE;
        }
        uint32_t nm1 = count - 1u;
        buf[0] = (uint8_t)(nm1 >> 8);
        buf[1] = (uint8_t)nm1;
        chk = buf[0] ^ buf[1];
        off = 2;
        for (uint32_t i = 0; i < count; i++) {
            uint32_t page = first + i;
            buf[off++] = (uint8_t)(page >> 8);
            buf[off++] = (uint8_t)page;
            chk ^= buf[off - 2];
            chk ^= buf[off - 1];
        }
        buf[off++] = chk;
        if (an_write(p, buf, off) != AN_OK) {
            return AN_ERR_UART;
        }
    } else {
        if (count > 128u) {
            return AN_ERR_ARG; /* classic erase carries the count in one byte */
        }
        rc = an3155_send_cmd(p, AN_CMD_ERASE);
        if (rc != AN_OK) {
            return rc;
        }
        if (an_wait_ack(p, AN_TIMEOUT_ACK_MS) != AN_OK) {
            return AN_ERR_ERASE;
        }
        uint8_t nm1 = (uint8_t)(count - 1u);
        buf[0] = nm1;
        chk = nm1;
        off = 1;
        for (uint32_t i = 0; i < count; i++) {
            uint8_t page = (uint8_t)(first + i);
            buf[off++] = page;
            chk ^= page;
        }
        buf[off++] = chk;
        if (an_write(p, buf, off) != AN_OK) {
            return AN_ERR_UART;
        }
    }

    if (an_wait_ack(p, AN_TIMEOUT_ERASE_MS) != AN_OK) {
        return AN_ERR_ERASE;
    }
    return AN_OK;
}

/* ------------------------------------------------------------------------- */
/* High level flow                                                           */
/* ------------------------------------------------------------------------- */

static int an_enter_isp(an3155_port_t *p, uint32_t *sync_ms, an3155_result_t *res)
{
    int64_t t0 = esp_timer_get_time();

    an_set_isp_line(p);

    for (int attempt = 0; attempt < AN_RETRY_SYNC; attempt++) {
        gpio_set_level((gpio_num_t)p->boot0_gpio, 1);
        gpio_set_level((gpio_num_t)p->nrst_gpio, 0);
        an_delay_ms(5);
        gpio_set_level((gpio_num_t)p->nrst_gpio, 1);
        an_delay_ms(10);
        (void)uart_flush_input((uart_port_t)p->uart_num);

        uint8_t sync = AN_SYNC_BYTE;
        if (an_write(p, &sync, 1) != AN_OK) {
            continue;
        }
        (void)uart_wait_tx_done((uart_port_t)p->uart_num, pdMS_TO_TICKS(50));
        if (an_wait_ack(p, AN_TIMEOUT_SYNC_MS) == AN_OK) {
            if (sync_ms != NULL) {
                *sync_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
            }
            ESP_LOGD(TAG, "ISP sync ok on attempt %d", attempt + 1);
            return AN_OK;
        }
        if (res != NULL) {
            res->status = (uint8_t)AN_ERR_SYNC;
        }
    }
    return AN_ERR_SYNC;
}

static int an_verify_range(an3155_port_t *p, const uint8_t *image, uint32_t size,
                           uint32_t total_padded, uint32_t *t_ms, an3155_progress_cb_t cb,
                           void *cb_user, uint32_t t_start)
{
    uint8_t expect[AN_WRITE_CHUNK];
    uint8_t got[AN_READ_CHUNK];
    int64_t t0 = esp_timer_get_time();

    for (uint32_t off = 0; off < total_padded; off += AN_READ_CHUNK) {
        uint32_t chunk = total_padded - off;
        if (chunk > AN_READ_CHUNK) {
            chunk = AN_READ_CHUNK;
        }
        uint32_t from_image = (off < size) ? (size - off) : 0u;
        if (from_image > chunk) {
            from_image = chunk;
        }
        memset(expect, 0xFF, sizeof(expect));
        if (from_image > 0u) {
            memcpy(expect, image + off, from_image);
        }
        int rc = an_cmd_read(p, APP_BASE + off, got, chunk);
        if (rc != AN_OK) {
            return (rc == AN_ERR_TIMEOUT) ? AN_ERR_TIMEOUT : AN_ERR_VERIFY;
        }
        if (memcmp(expect, got, chunk) != 0) {
            return AN_ERR_VERIFY;
        }
        if (cb != NULL && (off % (AN_READ_CHUNK * 16u) == 0u)) {
            uint8_t pct = (uint8_t)((uint64_t)off * 100u / total_padded);
            cb((uint8_t)BR_STAGE_VERIFY, pct, (uint32_t)((esp_timer_get_time() - t_start) / 1000),
               cb_user);
        }
    }
    *t_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    return AN_OK;
}

static int an_write_image(an3155_port_t *p, const uint8_t *image, uint32_t size,
                          uint32_t *t_ms, an3155_progress_cb_t cb, void *cb_user,
                          uint32_t t_start)
{
    uint8_t block[AN_WRITE_CHUNK];
    int64_t t0 = esp_timer_get_time();

    for (uint32_t off = 0; off < size; off += AN_WRITE_CHUNK) {
        uint32_t chunk = size - off;
        if (chunk > AN_WRITE_CHUNK) {
            chunk = AN_WRITE_CHUNK;
        }
        uint32_t padded = (chunk + 3u) & ~3u; /* AN3155 needs 4-byte multiples */
        memset(block, 0xFF, sizeof(block));
        memcpy(block, image + off, chunk);
        int rc = an_cmd_write(p, APP_BASE + off, block, padded);
        if (rc != AN_OK) {
            return (rc == AN_ERR_TIMEOUT) ? AN_ERR_TIMEOUT : AN_ERR_WRITE;
        }
        if (cb != NULL && (off % (AN_WRITE_CHUNK * 8u) == 0u)) {
            uint8_t pct = (uint8_t)((uint64_t)off * 100u / size);
            cb((uint8_t)BR_STAGE_WRITE, pct, (uint32_t)((esp_timer_get_time() - t_start) / 1000),
               cb_user);
        }
    }
    *t_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    return AN_OK;
}

int an3155_flash_image(an3155_port_t *p, const uint8_t *image, uint32_t size,
                       bool skip_boot_check, an3155_boot_probe_t probe, void *probe_user,
                       an3155_result_t *res, an3155_progress_cb_t cb, void *cb_user)
{
    an3155_result_t local;
    int rc;
    uint32_t t_start;

    if (res == NULL) {
        res = &local;
    }
    memset(res, 0, sizeof(*res));
    if (p == NULL || image == NULL || size == 0u || size > (uint32_t)APP_MAX_BYTES) {
        res->status = (uint8_t)AN_ERR_SIZE;
        return AN_ERR_SIZE;
    }
    t_start = an_now_ms();
    res->status = (uint8_t)AN_ERR_ARG;
    res->stage_done = 0;

    /* 1) Enter ROM ISP: BOOT0=1, NRST pulse, sync 0x7F -> 0x79 (<=5 attempts). */
    if (cb != NULL) {
        cb((uint8_t)BR_STAGE_SYNC, 0u, 0u, cb_user);
    }
    rc = an_enter_isp(p, &res->sync_ms, res);
    if (rc != AN_OK) {
        res->status = (uint8_t)AN_ERR_SYNC;
        an3155_restore_app_mode(p);
        return AN_ERR_SYNC;
    }
    res->stage_done = (uint8_t)BR_STAGE_SYNC;
    if (cb != NULL) {
        cb((uint8_t)BR_STAGE_SYNC, 100u, res->sync_ms, cb_user);
    }

    /* 2) Whitelisted handshake: GET (command bitmap), GVR (version), GID (PID). */
    if (an_cmd_get(p) != AN_OK) {
        res->status = (uint8_t)AN_ERR_GET;
        an3155_restore_app_mode(p);
        return AN_ERR_GET;
    }
    res->used_extended_erase = p->has_extended_erase;
    (void)an_cmd_gvr(p); /* informational; a bootloader that lacks it is fine */
    res->bl_version = p->bl_version;

    if (an_cmd_gid(p) != AN_OK) {
        res->status = (uint8_t)AN_ERR_PID;
        an3155_restore_app_mode(p);
        return AN_ERR_PID;
    }
    res->pid_hi = (uint8_t)(p->pid >> 8);
    res->pid_lo = (uint8_t)(p->pid & 0xFFu);
    if (p->pid != (uint16_t)AN_EXPECTED_PID) {
        /* Wrong target: abort BEFORE any erase/write ever happens. */
        res->status = (uint8_t)AN_ERR_PID;
        an3155_restore_app_mode(p);
        return AN_ERR_PID;
    }

    /* 3) Read-protection precheck: a readable word at APP_BASE is required. */
    {
        uint8_t probe_word[4];
        int prc = an_cmd_read(p, APP_BASE, probe_word, 4u);
        if (prc != AN_OK) {
            /* NACK/timeout right at the command ACK means the part is read
             * protected.  Never attempt any unlock. */
            res->read_protected = true;
            res->status = (uint8_t)AN_ERR_READ_PROTECTED;
            an3155_restore_app_mode(p);
            return AN_ERR_READ_PROTECTED;
        }
    }

    /* 4) Erase exactly ceil(size/1024) pages, clamped to 0..APP_LAST_PAGE. */
    {
        uint32_t pages = (size + (FLASH_PAGE_SIZE - 1u)) / FLASH_PAGE_SIZE;
        uint32_t last_page;
        if (pages == 0u) {
            pages = 1u;
        }
        last_page = pages - 1u;
        if (last_page > (uint32_t)APP_LAST_PAGE) {
            last_page = (uint32_t)APP_LAST_PAGE;
        }
        uint32_t first_page = (uint32_t)APP_FIRST_PAGE;
        uint32_t total = last_page - first_page + 1u;
        int64_t t0 = esp_timer_get_time();

        for (uint32_t done = 0; done < total; done += AN_ERASE_BATCH) {
            uint32_t batch = total - done;
            if (batch > AN_ERASE_BATCH) {
                batch = AN_ERASE_BATCH;
            }
            if (an_cmd_erase(p, first_page + done, batch) != AN_OK) {
                res->status = (uint8_t)AN_ERR_ERASE;
                an3155_restore_app_mode(p);
                return AN_ERR_ERASE;
            }
            if (cb != NULL) {
                uint8_t pct = (uint8_t)((uint64_t)(done + batch) * 100u / total);
                cb((uint8_t)BR_STAGE_ERASE, pct,
                   (uint32_t)((esp_timer_get_time() - t_start) / 1000), cb_user);
            }
        }
        res->erase_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
    }
    res->stage_done = (uint8_t)BR_STAGE_ERASE;

    /* 5) Write the image. */
    rc = an_write_image(p, image, size, &res->write_ms, cb, cb_user, t_start);
    if (rc != AN_OK) {
        res->status = (uint8_t)rc;
        an3155_restore_app_mode(p);
        return rc;
    }
    res->stage_done = (uint8_t)BR_STAGE_WRITE;

    /* 6) Full read-back verify of every programmed byte. */
    {
        uint32_t total_padded = (size + 3u) & ~3u;
        rc = an_verify_range(p, image, size, total_padded, &res->verify_ms, cb, cb_user,
                             t_start);
        if (rc != AN_OK) {
            res->status = (uint8_t)rc;
            an3155_restore_app_mode(p);
            return rc;
        }
    }
    res->stage_done = (uint8_t)BR_STAGE_VERIFY;

    /* 7) Back to application mode, BOOT0=0, reset, wait for the app heartbeat. */
    {
        int64_t t0 = esp_timer_get_time();
        an3155_restore_app_mode(p);
        gpio_set_level((gpio_num_t)p->boot0_gpio, 0);
        gpio_set_level((gpio_num_t)p->nrst_gpio, 0);
        an_delay_ms(5);
        gpio_set_level((gpio_num_t)p->nrst_gpio, 1);
        an_delay_ms(10);

        if (skip_boot_check) {
            res->boot_check_ms = 0u;
        } else {
            if (cb != NULL) {
                cb((uint8_t)BR_STAGE_BOOT_CHECK, 0u,
                   (uint32_t)((esp_timer_get_time() - t_start) / 1000), cb_user);
            }
            uint32_t elapsed = 0;
            int brc = (probe != NULL)
                          ? probe(p->uart_num, AN_BOOT_CHECK_MS, &elapsed, probe_user)
                          : (int)AN_ERR_BOOT_CHECK;
            res->boot_check_ms = (uint32_t)((esp_timer_get_time() - t0) / 1000);
            if (brc != 0) {
                res->status = (uint8_t)AN_ERR_BOOT_CHECK;
                return AN_ERR_BOOT_CHECK;
            }
            (void)elapsed;
        }
    }
    res->stage_done = skip_boot_check ? (uint8_t)BR_STAGE_VERIFY
                                      : (uint8_t)BR_STAGE_BOOT_CHECK;
    res->status = (uint8_t)AN_OK;
    return AN_OK;
}
