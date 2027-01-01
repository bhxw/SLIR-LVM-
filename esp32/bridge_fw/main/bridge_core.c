/* TrustLogic ESP32-S3 bridge core.
 *
 * Responsibilities
 *   1. Inner-frame routing between the PC (UART0) and STM32-A/B (UART1/UART2).
 *   2. Bridge command handling: BR_PING, BR_SET_BAUD, the BR_FILE_BEGIN /
 *      BR_FILE_CHUNK / BR_FILE_END upload trio, BR_FLASH_STM32,
 *      BR_GET_STATUS, BR_SET_APP_BAUD, BR_AUDIO_CTRL, BR_GET_LOG.
 *   3. Trusted file delivery into SPIFFS (/files) with SHA-256 verification and
 *      atomic rename replacement.
 *   4. Synchronous AN3155 flashing with BR_FLASH_PROGRESS / BR_FLASH_RESULT,
 *      golden-image rollback and a full 32-byte BrFlashResult report.
 *   5. 32-entry RAM diagnostic ring so UART0 can stay binary-clean.
 */
#include "bridge_core.h"

#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "an3155.h"
#include "board_pins_gen.h"
#include "bridge_proto.h"
#include "driver/gpio.h"
#include "driver/uart.h"
#include "esp_log.h"
#include "esp_spiffs.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "i2s_audio.h"
#include "safevm_abi.h"
#include "sha256_mini.h"

static const char *TAG = "tl_bridge";

#define BRIDGE_VER 1u
#define HOST_UART BOARD_BRIDGE_UART_NUM
#define HOST_RX_BUF 16384
#define LINK_RX_BUF 4096

#define HOST_TASK_STACK 12288
#define HOST_TASK_PRIO 6
#define LINK_TASK_STACK 4096
#define LINK_TASK_PRIO 5

#define DBG_RING_N 32
#define DBG_LINE_LEN 56

#define FS_BASE "/files"

/* ------------------------------------------------------------------------- */
/* State                                                                     */
/* ------------------------------------------------------------------------- */

typedef struct {
    uint8_t node; /* 1 = STM32-A, 2 = STM32-B */
    int uart_num;
    an3155_port_t isp;
    SemaphoreHandle_t io_lock; /* held by the flasher to take the UART over */
    volatile bool paused;
    volatile bool in_flash;
    volatile bool link_errors;
    tl_parser_t parser;
    tl_frame_t frame;
    uint32_t frames_rx;
    uint32_t frames_forwarded;
    uint32_t last_heartbeat_ms;
} stm_link_t;

static stm_link_t g_link[2];

static bool g_inited;
static bool g_started;
static bool g_fs_ok;
static bool g_suppressed;
static uint32_t g_host_baud = BOARD_BAUD_BRIDGE_BOOT;
static uint32_t g_app_baud = BOARD_BAUD_APP_UART;
static uint16_t g_async_seq;
static uint32_t g_host_frames;
static uint32_t g_host_errs;
static uint32_t g_fwd_to_host;
static uint32_t g_last_flash_status;
static uint32_t g_boot_ms;

/* Upload session (one at a time; the PC protocol is strictly sequential). */
typedef struct {
    bool active;
    uint32_t file_id;
    uint32_t total_size;
    uint32_t written;
    uint8_t sha_decl[32];
    FILE *fp;
    char tmp_path[48];
} upload_t;
static upload_t g_up;

/* 32-entry fixed diagnostic ring. */
static char g_dbg[DBG_RING_N][DBG_LINE_LEN];
static uint8_t g_dbg_head;
static uint8_t g_dbg_count;
static SemaphoreHandle_t g_dbg_mtx;

static void host_errs_inc(void)
{
    g_host_errs++;
}

static uint32_t now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

static uint32_t rd_u32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void wr_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

/* ------------------------------------------------------------------------- */
/* Diagnostics                                                               */
/* ------------------------------------------------------------------------- */

void bridge_log(const char *fmt, ...)
{
    char line[DBG_LINE_LEN];
    va_list ap;

    va_start(ap, fmt);
    (void)vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    line[sizeof(line) - 1] = '\0';

    if (g_dbg_mtx != NULL && xSemaphoreTake(g_dbg_mtx, pdMS_TO_TICKS(20)) == pdTRUE) {
        (void)snprintf(g_dbg[g_dbg_head], DBG_LINE_LEN, "%s", line);
        g_dbg_head = (uint8_t)((g_dbg_head + 1u) % DBG_RING_N);
        if (g_dbg_count < DBG_RING_N) {
            g_dbg_count++;
        }
        (void)xSemaphoreGive(g_dbg_mtx);
    }
    if (!g_suppressed) {
        ESP_LOGI(TAG, "%s", line);
    }
}

void bridge_suppress_console_logs(void)
{
    if (g_suppressed) {
        return;
    }
    g_suppressed = true;
    (void)uart_wait_tx_done((uart_port_t)HOST_UART, pdMS_TO_TICKS(100));
    vTaskDelay(pdMS_TO_TICKS(20));
    esp_log_level_set("*", ESP_LOG_NONE);
}

bool bridge_console_suppressed(void)
{
    return g_suppressed;
}

/* ------------------------------------------------------------------------- */
/* SPIFFS helpers                                                            */
/* ------------------------------------------------------------------------- */

static bool fs_mount(void)
{
    esp_vfs_spiffs_conf_t conf = {
        .base_path = FS_BASE,
        .partition_label = "storage",
        .max_files = 8,
        .format_if_mount_failed = true,
    };
    esp_err_t err = esp_vfs_spiffs_register(&conf);
    if (err != ESP_OK) {
        return false;
    }
    size_t total = 0;
    size_t used = 0;
    if (esp_spiffs_info("storage", &total, &used) != ESP_OK) {
        return false;
    }
    return true;
}

static uint32_t fs_free_bytes(void)
{
    size_t total = 0;
    size_t used = 0;

    if (!g_fs_ok) {
        return 0;
    }
    if (esp_spiffs_info("storage", &total, &used) != ESP_OK) {
        return 0;
    }
    return (uint32_t)((total > used) ? (total - used) : 0u);
}

static void file_path(uint32_t file_id, char *out, size_t out_len)
{
    (void)snprintf(out, out_len, FS_BASE "/f_%u.bin", (unsigned)file_id);
}

static void temp_path(uint32_t file_id, char *out, size_t out_len)
{
    (void)snprintf(out, out_len, FS_BASE "/tmp_%u", (unsigned)file_id);
}

static void golden_path(uint8_t node, char *out, size_t out_len)
{
    (void)snprintf(out, out_len, FS_BASE "/confirmed_%u.bin", (unsigned)node);
}

static void golden_tmp_path(uint8_t node, char *out, size_t out_len)
{
    (void)snprintf(out, out_len, FS_BASE "/confirmed_%u.tmp", (unsigned)node);
}

static bool file_read_all(const char *path, uint8_t *buf, uint32_t expect_size)
{
    bool ok = false;
    FILE *f = fopen(path, "rb");

    if (f == NULL) {
        return false;
    }
    size_t got = fread(buf, 1, expect_size, f);
    if (got == expect_size && fgetc(f) == EOF) {
        ok = true;
    }
    (void)fclose(f);
    return ok;
}

static bool file_sha256(const char *path, uint32_t expect_size, uint8_t out[32])
{
    uint8_t buf[256];
    uint32_t total = 0;
    size_t n;
    bool ok = true;
    sha256_ctx_t ctx;
    FILE *f = fopen(path, "rb");

    if (f == NULL) {
        return false;
    }
    sha256_init(&ctx);
    while ((n = fread(buf, 1, sizeof(buf), f)) > 0u) {
        sha256_update(&ctx, buf, n);
        total += (uint32_t)n;
    }
    if (ferror(f) != 0) {
        ok = false;
    }
    (void)fclose(f);
    if (!ok || total != expect_size) {
        return false;
    }
    sha256_final(&ctx, out);
    return true;
}

static bool file_exists_nonempty(const char *path, uint32_t *size_out)
{
    struct stat st;

    if (stat(path, &st) != 0) {
        return false;
    }
    if (st.st_size <= 0) {
        return false;
    }
    if (size_out != NULL) {
        *size_out = (uint32_t)st.st_size;
    }
    return true;
}

/* Atomic replacement: write tmp, flush, then rename over the target. */
static bool copy_file_atomic(const char *src, const char *dst_tmp, const char *dst)
{
    uint8_t buf[512];
    size_t n;
    FILE *in = fopen(src, "rb");
    FILE *out;
    bool ok = true;

    if (in == NULL) {
        return false;
    }
    out = fopen(dst_tmp, "wb");
    if (out == NULL) {
        (void)fclose(in);
        return false;
    }
    while ((n = fread(buf, 1, sizeof(buf), in)) > 0u) {
        if (fwrite(buf, 1, n, out) != n) {
            ok = false;
            break;
        }
    }
    if (ok && fflush(out) != 0) {
        ok = false;
    }
    if (ok) {
        (void)fsync(fileno(out));
    }
    (void)fclose(out);
    (void)fclose(in);
    if (!ok) {
        (void)remove(dst_tmp);
        return false;
    }
    (void)remove(dst);
    if (rename(dst_tmp, dst) != 0) {
        (void)remove(dst_tmp);
        return false;
    }
    return true;
}

/* ------------------------------------------------------------------------- */
/* Replies                                                                   */
/* ------------------------------------------------------------------------- */

static void reply_ack(uint8_t req_type, uint16_t seq, uint8_t status)
{
    (void)tl_tx_ack(HOST_UART, (uint8_t)ADDR_HOST, req_type, seq, status);
}

static void reply_nack(uint8_t req_type, uint16_t seq, uint8_t status)
{
    uint8_t p[4];
    p[0] = req_type;
    p[1] = (uint8_t)(seq & 0xFFu);
    p[2] = (uint8_t)((seq >> 8) & 0xFFu);
    p[3] = status;
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)MSG_NACK, seq, p, 4);
}

/* ------------------------------------------------------------------------- */
/* Link arbitration (UART takeover for AN3155)                               */
/* ------------------------------------------------------------------------- */

static stm_link_t *link_by_node(uint8_t node)
{
    if (node == 1u) {
        return &g_link[0];
    }
    if (node == 2u) {
        return &g_link[1];
    }
    return NULL;
}

static bool link_pause(stm_link_t *link)
{
    link->paused = true;
    if (xSemaphoreTake(link->io_lock, pdMS_TO_TICKS(2000)) != pdTRUE) {
        link->paused = false;
        return false;
    }
    return true; /* lock stays held until link_resume() */
}

static void link_resume(stm_link_t *link)
{
    link->in_flash = false;
    link->paused = false;
    (void)xSemaphoreGive(link->io_lock);
}

/* ------------------------------------------------------------------------- */
/* AN3155 callbacks                                                          */
/* ------------------------------------------------------------------------- */

static void flash_progress_cb(uint8_t stage, uint8_t pct, uint32_t elapsed_ms, void *user)
{
    stm_link_t *link = (stm_link_t *)user;
    uint8_t p[8];

    p[0] = stage;
    p[1] = pct;
    p[2] = (link != NULL) ? link->node : 0u;
    p[3] = 0;
    wr_u32(&p[4], elapsed_ms);
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)BR_FLASH_PROGRESS, g_async_seq++, p, 8);
}

/* Listen on the freshly reset STM32 link for MSG_PONG / MSG_TELEMETRY. */
static int boot_probe_cb(int uart_num, uint32_t timeout_ms, uint32_t *elapsed_ms, void *user)
{
    static tl_parser_t parser;
    tl_frame_t frame;
    uint8_t buf[64];
    stm_link_t *link = (stm_link_t *)user;
    uint8_t dst = (link != NULL && link->node == 2u) ? (uint8_t)ADDR_STM32_B
                                                     : (uint8_t)ADDR_STM32_A;
    uint32_t t0 = now_ms();
    uint32_t next_ping = 0;
    uint16_t ping_seq = 0;

    memset(&parser, 0, sizeof(parser));
    (void)uart_flush_input((uart_port_t)uart_num);

    while ((now_ms() - t0) < timeout_ms) {
        uint32_t t = now_ms();
        if (t >= next_ping) {
            /* STM32 also pushes APP_HELLO (MSG_PONG) for the first 15 s, but an
             * active MSG_PING makes the check deterministic for older firmware. */
            (void)tl_tx_frame(uart_num, (uint8_t)ADDR_ESP32, dst, (uint8_t)MSG_PING,
                              ping_seq++, NULL, 0);
            next_ping = t + 500u;
        }
        int n = uart_read_bytes((uart_port_t)uart_num, buf, sizeof(buf), pdMS_TO_TICKS(50));
        for (int i = 0; i < n; i++) {
            if (tl_parser_push(&parser, buf[i], &frame)) {
                if (frame.type == (uint8_t)MSG_PONG || frame.type == (uint8_t)MSG_TELEMETRY) {
                    if (elapsed_ms != NULL) {
                        *elapsed_ms = now_ms() - t0;
                    }
                    return 0;
                }
            }
        }
    }
    if (elapsed_ms != NULL) {
        *elapsed_ms = now_ms() - t0;
    }
    return (int)AN_ERR_BOOT_CHECK;
}

/* Reject images that clearly are not an STM32 vector table.  This is a
 * bricking guard, not a trust boundary (HMAC/SHA checks live on the PC side). */
static bool image_looks_flashable(const uint8_t *img, uint32_t size)
{
    uint32_t sp;
    uint32_t reset;

    if (size < 8u) {
        return false;
    }
    sp = rd_u32(img);
    reset = rd_u32(img + 4u);
    if (sp < 0x20000000u || sp > 0x20010000u) {
        return false; /* outside SRAM */
    }
    if (reset < 0x08000000u || reset >= 0x08010000u) {
        return false; /* outside the STM32 application region */
    }
    if ((reset & 1u) == 0u) {
        return false; /* Cortex-M reset vector must have the Thumb bit set */
    }
    return true;
}

/* Re-flash the last known-good image after a failed attempt. */
static int golden_rollback(stm_link_t *link, an3155_result_t *res)
{
    char path[48];
    uint8_t *buf;
    uint32_t size = 0;
    int rc;

    golden_path(link->node, path, sizeof(path));
    if (!file_exists_nonempty(path, &size) || size > (uint32_t)APP_MAX_BYTES) {
        return (int)AN_ERR_ROLLBACK;
    }
    buf = (uint8_t *)malloc(size);
    if (buf == NULL) {
        return (int)AN_ERR_ROLLBACK;
    }
    if (!file_read_all(path, buf, size)) {
        free(buf);
        return (int)AN_ERR_ROLLBACK;
    }
    bridge_log("rollback: reflashing %s (%u B)", path, (unsigned)size);
    rc = an3155_flash_image(&link->isp, buf, size, false, boot_probe_cb, link, res,
                            flash_progress_cb, link);
    free(buf);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* BR_FILE_* handlers                                                        */
/* ------------------------------------------------------------------------- */

static void up_abort(void)
{
    if (g_up.fp != NULL) {
        (void)fclose(g_up.fp);
        g_up.fp = NULL;
    }
    if (g_up.active && g_up.tmp_path[0] != '\0') {
        (void)remove(g_up.tmp_path);
    }
    g_up.active = false;
    g_up.written = 0;
    g_up.tmp_path[0] = '\0';
}

static void h_file_begin(uint16_t seq, const uint8_t *p, uint16_t len)
{
    /* [file_id u32][total_size u32][sha256 32B][name ...] */
    if (len < 40u) {
        reply_nack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t file_id = rd_u32(p);
    uint32_t total = rd_u32(p + 4u);

    if (total == 0u || total > (uint32_t)APP_MAX_BYTES) {
        reply_nack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (!g_fs_ok) {
        reply_nack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    if (fs_free_bytes() < total) {
        reply_nack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    up_abort();
    memset(&g_up, 0, sizeof(g_up));
    g_up.file_id = file_id;
    g_up.total_size = total;
    memcpy(g_up.sha_decl, p + 8u, sizeof(g_up.sha_decl));
    temp_path(file_id, g_up.tmp_path, sizeof(g_up.tmp_path));
    (void)remove(g_up.tmp_path);
    g_up.fp = fopen(g_up.tmp_path, "wb");
    if (g_up.fp == NULL) {
        reply_nack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    g_up.active = true;
    bridge_log("file_begin id=%u size=%u", (unsigned)file_id, (unsigned)total);
    reply_ack((uint8_t)BR_FILE_BEGIN, seq, (uint8_t)ST_OK);
}

static void h_file_chunk(uint16_t seq, const uint8_t *p, uint16_t len)
{
    /* [file_id u32][offset u32][data <= 480] */
    if (len < 9u) {
        host_errs_inc();
        reply_nack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t file_id = rd_u32(p);
    uint32_t offset = rd_u32(p + 4u);
    uint16_t dlen = (uint16_t)(len - 8u);

    if (!g_up.active || g_up.fp == NULL || file_id != g_up.file_id) {
        reply_nack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (offset != g_up.written) {
        /* Out-of-order chunk: the PC must resend from 0 (frozen rule). */
        up_abort();
        reply_nack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if ((uint32_t)dlen > g_up.total_size - g_up.written) {
        up_abort();
        reply_nack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (dlen > 0u && fwrite(p + 8u, 1, dlen, g_up.fp) != dlen) {
        up_abort();
        reply_nack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    g_up.written += dlen;
    reply_ack((uint8_t)BR_FILE_CHUNK, seq, (uint8_t)ST_OK);
}

static void h_file_end(uint16_t seq, const uint8_t *p, uint16_t len)
{
    uint8_t sha[32];
    char final_path[48];
    bool ok = false;

    if (len < 4u) {
        reply_nack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t file_id = rd_u32(p);
    if (!g_up.active || g_up.fp == NULL || file_id != g_up.file_id) {
        reply_nack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (g_up.written != g_up.total_size) {
        up_abort();
        reply_nack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (fflush(g_up.fp) != 0) {
        up_abort();
        reply_nack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    (void)fsync(fileno(g_up.fp));
    (void)fclose(g_up.fp);
    g_up.fp = NULL;

    if (file_sha256(g_up.tmp_path, g_up.total_size, sha) &&
        memcmp(sha, g_up.sha_decl, sizeof(sha)) == 0) {
        file_path(file_id, final_path, sizeof(final_path));
        (void)remove(final_path);
        if (rename(g_up.tmp_path, final_path) == 0) {
            ok = true;
        }
    }
    if (ok) {
        bridge_log("file_end id=%u size=%u sha ok", (unsigned)file_id,
                   (unsigned)g_up.total_size);
        g_up.active = false;
        g_up.tmp_path[0] = '\0';
        reply_ack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_OK);
    } else {
        bridge_log("file_end id=%u sha/size mismatch", (unsigned)file_id);
        up_abort();
        reply_nack((uint8_t)BR_FILE_END, seq, (uint8_t)ST_ERR_BAD_CRC);
    }
}

/* ------------------------------------------------------------------------- */
/* BR_FLASH_STM32                                                            */
/* ------------------------------------------------------------------------- */

static void h_flash_stm32(uint16_t seq, const uint8_t *p, uint16_t len)
{
    BrFlashResult out;
    an3155_result_t res;
    an3155_result_t res_rb;
    uint8_t *image = NULL;
    char fpath[48];
    uint32_t size = 0;
    uint32_t t_total;
    uint8_t node;
    uint8_t opts;
    bool skip_boot_check;
    bool allow_golden;
    bool allow_any_image;
    bool rollback_done = false;
    uint8_t final_status = (uint8_t)AN_ERR_ARG;
    uint8_t stage_done;
    int rc;
    int rrc = (int)AN_OK;

    memset(&out, 0, sizeof(out));
    memset(&res, 0, sizeof(res));
    memset(&res_rb, 0, sizeof(res_rb));

    if (len < 8u) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t file_id = rd_u32(p);
    node = p[4];
    opts = p[5];
    skip_boot_check = (opts & 0x1u) != 0u;
    allow_golden = ((opts & 0x2u) != 0u) || !skip_boot_check;
    allow_any_image = (opts & 0x4u) != 0u;

    stm_link_t *link = link_by_node(node);
    if (link == NULL) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    if (link->in_flash) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BUSY);
        return;
    }
    if (!g_fs_ok) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    file_path(file_id, fpath, sizeof(fpath));
    if (!file_exists_nonempty(fpath, &size) || size > (uint32_t)APP_MAX_BYTES) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    image = (uint8_t *)malloc(size);
    if (image == NULL) {
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_NO_SPACE);
        return;
    }
    if (!file_read_all(fpath, image, size)) {
        free(image);
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BAD_CRC);
        return;
    }
    if (!allow_any_image && !image_looks_flashable(image, size)) {
        free(image);
        bridge_log("flash refused: image %s is not a valid STM32 vector table",
                   fpath);
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }

    /* Take the STM32 UART over before acknowledging, so the very first ISP byte
     * can never be swallowed by the routing task. */
    if (!link_pause(link)) {
        free(image);
        reply_nack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_ERR_BUSY);
        return;
    }
    link->in_flash = true;
    reply_ack((uint8_t)BR_FLASH_STM32, seq, (uint8_t)ST_OK);
    bridge_log("flash start node=%u file=%s size=%u opts=%u", (unsigned)node, fpath,
               (unsigned)size, (unsigned)opts);
    t_total = now_ms();

    rc = an3155_flash_image(&link->isp, image, size, skip_boot_check, boot_probe_cb, link,
                            &res, flash_progress_cb, link);
    final_status = (uint8_t)rc;
    stage_done = res.stage_done;

    if (rc != AN_OK) {
        bridge_log("flash failed node=%u rc=%u stage=%u", (unsigned)node, (unsigned)rc,
                   (unsigned)res.stage_done);
        /* Automatic golden rollback: restore the last known-good application so
         * the node is never left with a half-valid image. */
        rrc = golden_rollback(link, &res_rb);
        if (rrc == (int)AN_OK) {
            rollback_done = true;
            stage_done = (uint8_t)BR_STAGE_ROLLBACK;
            bridge_log("rollback ok node=%u", (unsigned)node);
        } else {
            final_status = (uint8_t)AN_ERR_ROLLBACK;
            bridge_log("rollback failed node=%u rc=%d", (unsigned)node, rrc);
        }
    } else if (allow_golden) {
        char gpath[48];
        char gtmp[48];
        golden_path(node, gpath, sizeof(gpath));
        golden_tmp_path(node, gtmp, sizeof(gtmp));
        if (copy_file_atomic(fpath, gtmp, gpath)) {
            bridge_log("golden updated node=%u -> %s", (unsigned)node, gpath);
        } else {
            bridge_log("golden update failed node=%u", (unsigned)node);
        }
    }

    /* Always leave the link in application mode before reporting. */
    an3155_restore_app_mode(&link->isp);
    link_resume(link);

    out.status = final_status;
    out.stage_done = stage_done;
    out.node = node;
    out.rollback_done = rollback_done ? 1u : 0u;
    out.sync_ms = res.sync_ms;
    out.erase_ms = res.erase_ms;
    out.write_ms = res.write_ms;
    out.verify_ms = res.verify_ms;
    out.boot_check_ms = res.boot_check_ms;
    out.total_ms = now_ms() - t_total;
    out.reserved = 0;

    g_last_flash_status = final_status;
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)BR_FLASH_RESULT, seq, (const uint8_t *)&out,
                      (uint16_t)sizeof(out));
    bridge_log("flash result node=%u status=%u rc=%u total=%u ms", (unsigned)node,
               (unsigned)final_status, (unsigned)rc, (unsigned)out.total_ms);
    free(image);
}

/* ------------------------------------------------------------------------- */
/* Audio / diagnostics commands                                              */
/* ------------------------------------------------------------------------- */

static void h_audio_ctrl(uint16_t seq, const uint8_t *p, uint16_t len)
{
    if (len < 2u) {
        reply_nack((uint8_t)TL_BR_AUDIO_CTRL, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    esp_err_t err = audio_ctrl(p[0], p[1]);
    bridge_log("audio ctrl cmd=%u param=%u -> %d", (unsigned)p[0], (unsigned)p[1],
               (int)err);
    reply_ack((uint8_t)TL_BR_AUDIO_CTRL, seq,
              (err == ESP_OK) ? (uint8_t)ST_OK : (uint8_t)ST_ERR_BAD_PARAM);
}

static void h_get_log(uint16_t seq, const uint8_t *p, uint16_t len)
{
    uint8_t out[3u + 8u * (1u + DBG_LINE_LEN)];
    uint8_t start = (len >= 1u) ? p[0] : 0u;
    uint8_t count = (len >= 2u) ? p[1] : 0u;
    size_t off = 3u;

    if (count > 8u) {
        count = 8u;
    }
    if (g_dbg_mtx != NULL && xSemaphoreTake(g_dbg_mtx, pdMS_TO_TICKS(50)) == pdTRUE) {
        uint8_t oldest;
        if (start >= g_dbg_count) {
            count = 0u;
        } else if ((uint16_t)start + count > g_dbg_count) {
            count = (uint8_t)(g_dbg_count - start);
        }
        oldest = (uint8_t)((g_dbg_head + DBG_RING_N - g_dbg_count) % DBG_RING_N);
        out[0] = g_dbg_count;
        out[1] = start;
        out[2] = count;
        for (uint8_t i = 0; i < count; i++) {
            uint8_t phys = (uint8_t)((oldest + start + i) % DBG_RING_N);
            size_t l = strnlen(g_dbg[phys], DBG_LINE_LEN);
            out[off++] = (uint8_t)l;
            memcpy(&out[off], g_dbg[phys], l);
            off += l;
        }
        (void)xSemaphoreGive(g_dbg_mtx);
    } else {
        out[0] = 0;
        out[1] = start;
        out[2] = 0;
    }
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)TL_BR_GET_LOG, seq, out, (uint16_t)off);
}

static void h_get_status(uint16_t seq)
{
    uint8_t p[32];

    wr_u32(&p[0], now_ms() - g_boot_ms);
    wr_u32(&p[4], g_host_frames);
    wr_u32(&p[8], g_link[0].frames_forwarded);
    wr_u32(&p[12], g_link[1].frames_forwarded);
    wr_u32(&p[16], g_host_errs);
    wr_u32(&p[20], (uint32_t)esp_get_free_heap_size());
    wr_u32(&p[24], fs_free_bytes());
    wr_u32(&p[28], g_last_flash_status);
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)BR_GET_STATUS, seq, p, (uint16_t)sizeof(p));
}

/* ------------------------------------------------------------------------- */
/* Host command dispatch                                                     */
/* ------------------------------------------------------------------------- */

static void h_ping(uint16_t seq)
{
    uint8_t p[16];

    /* '<IIII': bridge_ver, current baud, free heap, free SPIFFS bytes */
    wr_u32(&p[0], BRIDGE_VER);
    wr_u32(&p[4], g_host_baud);
    wr_u32(&p[8], (uint32_t)esp_get_free_heap_size());
    wr_u32(&p[12], fs_free_bytes());
    (void)tl_tx_frame(HOST_UART, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)BR_PONG, seq, p, (uint16_t)sizeof(p));
}

static void h_set_baud(uint16_t seq, const uint8_t *p, uint16_t len)
{
    if (len < 4u) {
        reply_nack((uint8_t)BR_SET_BAUD, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t baud = rd_u32(p);
    if (baud != BOARD_BAUD_BRIDGE_BOOT && baud != BOARD_BAUD_BRIDGE_FAST) {
        reply_nack((uint8_t)BR_SET_BAUD, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    /* ACK at the OLD baud first, drain the FIFO, then switch. */
    reply_ack((uint8_t)BR_SET_BAUD, seq, (uint8_t)ST_OK);
    (void)uart_wait_tx_done((uart_port_t)HOST_UART, pdMS_TO_TICKS(300));
    vTaskDelay(pdMS_TO_TICKS(60));
    (void)uart_flush_input((uart_port_t)HOST_UART);
    (void)uart_set_baudrate((uart_port_t)HOST_UART, baud);
    g_host_baud = baud;
    bridge_log("uart0 baud -> %u", (unsigned)baud);
}

static void h_set_app_baud(uint16_t seq, const uint8_t *p, uint16_t len)
{
    if (len < 4u) {
        reply_nack((uint8_t)BR_SET_APP_BAUD, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint32_t baud = rd_u32(p);
    if (baud < 9600u || baud > 3000000u) {
        reply_nack((uint8_t)BR_SET_APP_BAUD, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    g_app_baud = baud;
    for (int i = 0; i < 2; i++) {
        g_link[i].isp.app_baud = baud;
        if (!g_link[i].in_flash) {
            (void)uart_set_baudrate((uart_port_t)g_link[i].uart_num, baud);
        }
    }
    bridge_log("app uart baud -> %u", (unsigned)baud);
    reply_ack((uint8_t)BR_SET_APP_BAUD, seq, (uint8_t)ST_OK);
}

static void h_nrst_node(uint16_t seq, const uint8_t *p, uint16_t len)
{
    if (len < 1u) {
        reply_nack((uint8_t)BR_NRST_NODE, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    uint8_t target = p[0];
    uint32_t hold_ms = (len >= 2u && p[1] >= 5u) ? (uint32_t)p[1] : 8u;
    if (hold_ms > 100u) hold_ms = 100u;
    if (target > 2u) {
        reply_nack((uint8_t)BR_NRST_NODE, seq, (uint8_t)ST_ERR_BAD_PARAM);
        return;
    }
    for (int i = 0; i < 2; i++) {
        if (target != 0u && target != (uint8_t)(i + 1)) continue;
        stm_link_t *link = &g_link[i];
        if (link->in_flash) {
            reply_nack((uint8_t)BR_NRST_NODE, seq, (uint8_t)ST_ERR_BUSY);
            return;
        }
        if (xSemaphoreTake(link->io_lock, pdMS_TO_TICKS(200)) == pdTRUE) {
            /* BOOT0 must stay 0 so chip boots Flash app, never ROM bootloader. */
            gpio_set_level((gpio_num_t)link->isp.boot0_gpio, 0);
            gpio_set_level((gpio_num_t)link->isp.nrst_gpio, 0);
            vTaskDelay(pdMS_TO_TICKS(hold_ms));
            gpio_set_level((gpio_num_t)link->isp.nrst_gpio, 1);
            vTaskDelay(pdMS_TO_TICKS(2));
            (void)uart_flush_input((uart_port_t)link->uart_num);
            xSemaphoreGive(link->io_lock);
        }
    }
    bridge_log("nrst pulse target=%u hold=%u", (unsigned)target, (unsigned)hold_ms);
    reply_ack((uint8_t)BR_NRST_NODE, seq, (uint8_t)ST_OK);
}

static void route_frame(const tl_frame_t *f)
{
    bool to_a = (f->dst == (uint8_t)ADDR_STM32_A) || (f->dst == (uint8_t)ADDR_BROADCAST);
    bool to_b = (f->dst == (uint8_t)ADDR_STM32_B) || (f->dst == (uint8_t)ADDR_BROADCAST);
    bool any = false;

    for (int i = 0; i < 2; i++) {
        bool want = (i == 0) ? to_a : to_b;
        if (!want) {
            continue;
        }
        if (g_link[i].in_flash) {
            /* Node is being flashed; the application UART is currently speaking
             * the ROM bootloader protocol, so a routed frame cannot be served. */
            if (f->dst != (uint8_t)ADDR_BROADCAST) {
                reply_nack(f->type, f->seq, (uint8_t)ST_ERR_BUSY);
                return;
            }
            continue;
        }
        if (tl_tx_forward_inner(g_link[i].uart_num, f->raw, f->raw_len) > 0) {
            any = true;
        }
    }
    if (!any) {
        reply_nack(f->type, f->seq, (uint8_t)ST_ERR_BAD_PARAM);
    }
}

static void handle_host_frame(const tl_frame_t *f)
{
    g_host_frames++;
    bridge_suppress_console_logs();

    /* Anything addressed to an STM32 node (or broadcast) is transparently
     * routed, whatever its message type. */
    if (f->dst == (uint8_t)ADDR_STM32_A || f->dst == (uint8_t)ADDR_STM32_B ||
        f->dst == (uint8_t)ADDR_BROADCAST) {
        route_frame(f);
        return;
    }
    if (f->dst != (uint8_t)ADDR_ESP32) {
        host_errs_inc();
        return;
    }

    switch (f->type) {
    case BR_PING:
        h_ping(f->seq);
        break;
    case BR_SET_BAUD:
        h_set_baud(f->seq, f->payload, f->payload_len);
        break;
    case BR_FILE_BEGIN:
        h_file_begin(f->seq, f->payload, f->payload_len);
        break;
    case BR_FILE_CHUNK:
        h_file_chunk(f->seq, f->payload, f->payload_len);
        break;
    case BR_FILE_END:
        h_file_end(f->seq, f->payload, f->payload_len);
        break;
    case BR_FLASH_STM32:
        h_flash_stm32(f->seq, f->payload, f->payload_len);
        break;
    case BR_GET_STATUS:
        h_get_status(f->seq);
        break;
    case BR_SET_APP_BAUD:
        h_set_app_baud(f->seq, f->payload, f->payload_len);
        break;
    case TL_BR_NRST_NODE:
        h_nrst_node(f->seq, f->payload, f->payload_len);
        break;
    case TL_BR_AUDIO_CTRL:
        h_audio_ctrl(f->seq, f->payload, f->payload_len);
        break;
    case TL_BR_GET_LOG:
        h_get_log(f->seq, f->payload, f->payload_len);
        break;
    case TL_MSG_AUDIO_DOWN:
        if (f->payload_len > 4u) {
            audio_downlink_pcm(f->payload + 4u, (uint16_t)(f->payload_len - 4u));
        }
        break;
    default:
        reply_nack(f->type, f->seq, (uint8_t)ST_ERR_UNKNOWN_TYPE);
        break;
    }
}

/* ------------------------------------------------------------------------- */
/* STM32 -> host forwarding                                                  */
/* ------------------------------------------------------------------------- */

static void handle_stm_frame(stm_link_t *link, const tl_frame_t *f)
{
    link->frames_rx++;
    if (!link->in_flash) {
        if (tl_tx_forward_inner(HOST_UART, f->raw, f->raw_len) > 0) {
            link->frames_forwarded++;
            g_fwd_to_host++;
        }
    }
    if (f->dst == (uint8_t)ADDR_ESP32 &&
        (f->type == (uint8_t)MSG_PONG || f->type == (uint8_t)MSG_TELEMETRY)) {
        link->last_heartbeat_ms = now_ms();
    }
}

/* ------------------------------------------------------------------------- */
/* Tasks                                                                     */
/* ------------------------------------------------------------------------- */

static void host_uart_task(void *arg)
{
    static tl_parser_t parser;
    tl_frame_t frame;
    uint8_t buf[128];

    (void)arg;
    memset(&parser, 0, sizeof(parser));
    for (;;) {
        int n = uart_read_bytes((uart_port_t)HOST_UART, buf, sizeof(buf),
                                pdMS_TO_TICKS(20));
        if (n <= 0) {
            continue;
        }
        for (int i = 0; i < n; i++) {
            if (tl_parser_push(&parser, buf[i], &frame)) {
                handle_host_frame(&frame);
            }
        }
    }
}

static void stm_uart_task(void *arg)
{
    stm_link_t *link = (stm_link_t *)arg;
    uint8_t buf[128];

    for (;;) {
        if (xSemaphoreTake(link->io_lock, pdMS_TO_TICKS(50)) != pdTRUE) {
            continue; /* flasher owns the UART right now */
        }
        if (link->paused) {
            (void)xSemaphoreGive(link->io_lock);
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }
        int n = uart_read_bytes((uart_port_t)link->uart_num, buf, sizeof(buf),
                                pdMS_TO_TICKS(20));
        (void)xSemaphoreGive(link->io_lock);
        if (n <= 0) {
            continue;
        }
        for (int i = 0; i < n; i++) {
            if (tl_parser_push(&link->parser, buf[i], &link->frame)) {
                handle_stm_frame(link, &link->frame);
            }
        }
    }
}

/* ------------------------------------------------------------------------- */
/* Init                                                                      */
/* ------------------------------------------------------------------------- */

static bool host_uart_init(void)
{
    const uart_config_t cfg = {
        .baud_rate = (int)BOARD_BAUD_BRIDGE_FAST,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    esp_err_t err = uart_driver_install((uart_port_t)HOST_UART, HOST_RX_BUF, 0, 0, NULL, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart0 driver install failed: %d", (int)err);
        return false;
    }
    err = uart_param_config((uart_port_t)HOST_UART, &cfg);
    if (err != ESP_OK) {
        return false;
    }
    err = uart_set_pin((uart_port_t)HOST_UART, BOARD_BRIDGE_UART_TX_GPIO,
                       BOARD_BRIDGE_UART_RX_GPIO, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
    if (err != ESP_OK) {
        return false;
    }
    (void)uart_flush_input((uart_port_t)HOST_UART);
    g_host_baud = BOARD_BAUD_BRIDGE_FAST;
    return true;
}

static bool link_init(stm_link_t *link, int index)
{
    const uart_config_t cfg = {
        .baud_rate = (int)g_app_baud,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .source_clk = UART_SCLK_DEFAULT,
    };
    esp_err_t err = uart_driver_install((uart_port_t)link->uart_num, LINK_RX_BUF, 0, 0, NULL, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart%d driver install failed: %d", link->uart_num, (int)err);
        return false;
    }
    err = uart_param_config((uart_port_t)link->uart_num, &cfg);
    if (err != ESP_OK) {
        return false;
    }
    int tx = (index == 0) ? BOARD_UART_A_TX_GPIO : BOARD_UART_B_TX_GPIO;
    int rx = (index == 0) ? BOARD_UART_A_RX_GPIO : BOARD_UART_B_RX_GPIO;
    err = uart_set_pin((uart_port_t)link->uart_num, tx, rx, UART_PIN_NO_CHANGE,
                       UART_PIN_NO_CHANGE);
    if (err != ESP_OK) {
        return false;
    }
    link->io_lock = xSemaphoreCreateMutex();
    if (link->io_lock == NULL) {
        return false;
    }
    return true;
}

bool bridge_init(void)
{
    if (g_inited) {
        return true;
    }
    g_boot_ms = now_ms();
    memset(&g_dbg, 0, sizeof(g_dbg));
    g_dbg_mtx = xSemaphoreCreateMutex();
    if (g_dbg_mtx == NULL) {
        return false;
    }
    if (!tl_tx_init()) {
        return false;
    }

    g_fs_ok = fs_mount();
    bridge_log("spiffs %s free=%u B", g_fs_ok ? "mounted" : "UNAVAILABLE",
               (unsigned)fs_free_bytes());

    if (!sha256_self_test()) {
        bridge_log("ERROR: sha256 self-test failed");
    } else {
        bridge_log("sha256 self-test ok");
    }

    /* Link descriptors first, then their UARTs (so an3155 knows the pins). */
    memset(g_link, 0, sizeof(g_link));
    g_link[0].node = 1;
    g_link[0].uart_num = BOARD_UART_A_NUM;
    g_link[0].isp.uart_num = BOARD_UART_A_NUM;
    g_link[0].isp.boot0_gpio = BOARD_BOOT0_A_GPIO;
    g_link[0].isp.nrst_gpio = BOARD_NRST_A_GPIO;
    g_link[0].isp.app_baud = g_app_baud;
    g_link[0].isp.isp_baud = BOARD_BAUD_AN3155;
    g_link[1].node = 2;
    g_link[1].uart_num = BOARD_UART_B_NUM;
    g_link[1].isp.uart_num = BOARD_UART_B_NUM;
    g_link[1].isp.boot0_gpio = BOARD_BOOT0_B_GPIO;
    g_link[1].isp.nrst_gpio = BOARD_NRST_B_GPIO;
    g_link[1].isp.app_baud = g_app_baud;
    g_link[1].isp.isp_baud = BOARD_BAUD_AN3155;

    if (an3155_gpio_init(&g_link[0].isp) != (int)AN_OK ||
        an3155_gpio_init(&g_link[1].isp) != (int)AN_OK) {
        bridge_log("ERROR: BOOT0/NRST gpio init failed");
    }

    if (!host_uart_init()) {
        return false;
    }
    if (!link_init(&g_link[0], 0)) {
        return false;
    }
    if (!link_init(&g_link[1], 1)) {
        return false;
    }
    if (audio_init() != ESP_OK) {
        bridge_log("audio init failed (I2S unavailable)");
    }
    g_inited = true;
    bridge_log("bridge init done: uart0=%d uartA=%d uartB=%d", HOST_UART,
               g_link[0].uart_num, g_link[1].uart_num);
    return true;
}

bool bridge_start(void)
{
    if (g_started) {
        return true;
    }
    if (!g_inited && !bridge_init()) {
        return false;
    }
    if (xTaskCreate(host_uart_task, "bridge_host", HOST_TASK_STACK, NULL, HOST_TASK_PRIO,
                    NULL) != pdPASS) {
        return false;
    }
    char name[16];
    for (int i = 0; i < 2; i++) {
        (void)snprintf(name, sizeof(name), "bridge_link%d", i + 1);
        if (xTaskCreate(stm_uart_task, name, LINK_TASK_STACK, &g_link[i], LINK_TASK_PRIO,
                        NULL) != pdPASS) {
            return false;
        }
    }
    g_started = true;
    return true;
}
