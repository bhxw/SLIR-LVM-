/* Package store operations: staging, HMAC validation, 4-page write, activate,
 * confirm, rollback, shadow toggle and MSG_PKG_INFO reporting.
 *
 * All flash access goes through script_store.c + the STM32 HAL flash port; the
 * package is validated (header + body CRC + HMAC-SHA256 + static validator)
 * BEFORE any page is erased or programmed.
 */
#include <string.h>

#include "app_state.h"
#include "app_proto.h"
#include "board.h"
#include "crypto_mini.h"
#include "safevm.h"

extern const flash_port_t *stm32_flash_port(void);

/* Generated into the build directory by build_firmware.py (CMake-style cache
 * variable HMAC_KEY_HEX, default = the development key 0x01..0x20). */
#if defined(__has_include)
#if __has_include("hmac_key.h")
#include "hmac_key.h"
#endif
#endif
#ifndef TRUSTLOGIC_HMAC_KEY
#define TRUSTLOGIC_HMAC_KEY                                                     \
    {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C,   \
     0x0D, 0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18,   \
     0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20}
#endif

static const uint8_t s_hmac_key[32] = TRUSTLOGIC_HMAC_KEY;
static script_store_t s_store;

/* MSG_PKG_CHUNK staging area. One buffer, strictly sequential appends. */
static uint8_t s_stage_buf[PKG_MAX_TOTAL];
static uint32_t s_stage_total;
static uint32_t s_stage_received;

/* ------------------------------------------------------------- validation */

/* Full package integrity: static validator + HMAC-SHA256 over header||body. */
static int pkg_verify(const uint8_t *pkg, uint32_t pkg_len) {
    if (pkg == 0 || pkg_len < (PKG_HDR_SIZE + PKG_HMAC_SIZE)) return -1;
    if (pkg_len > PKG_MAX_TOTAL) return -1;
    PkgHeader hdr;
    memcpy(&hdr, pkg, sizeof(hdr));
    if (safevm_validate_pkg_fields(&hdr, pkg + PKG_HDR_SIZE, 0u, 0u) != SVM_VAL_OK) {
        return -2;
    }
    uint8_t mac[PKG_HMAC_SIZE];
    hmac_sha256(s_hmac_key, sizeof(s_hmac_key), pkg, pkg_len - PKG_HMAC_SIZE, mac);
    if (!const_time_eq(mac, pkg + pkg_len - PKG_HMAC_SIZE, PKG_HMAC_SIZE)) return -3;
    return 0;
}

/* ------------------------------------------------------- store plumbing  */

script_store_t *pkg_ops_store(void) { return &s_store; }

const uint8_t *pkg_ops_pkg_ptr(int32_t slot) { return script_store_pkg_ptr(&s_store, slot); }

void pkg_ops_init(void) {
    memset(&s_store, 0, sizeof(s_store));
    s_stage_total = 0;
    s_stage_received = 0;
    (void)flash_port_bind(stm32_flash_port());
    script_store_set_verify(pkg_verify);
    (void)script_store_init(&s_store);
}

static void set_flash_busy(uint8_t busy) {
    if (app_lock(200) == 0) {
        g_ctl.flash_busy = busy;
        app_unlock();
    }
}

/* Boot activation: highest-seq *confirmed* page, else the builtin default. */
void pkg_ops_boot_activate(void) {
    if (app_lock(1000) == 0) {
        int32_t slot = script_store_best_confirmed(&s_store);
        if (slot >= 0 && s_store.slot[slot].commit_ok) {
            const uint8_t *pkg = pkg_ops_pkg_ptr(slot);
            if (pkg != 0 && ctl_activate(pkg, s_store.slot[slot].pkg_len,
                                         s_store.slot[slot].seq, (uint32_t)slot, 0u) == 0) {
                app_unlock();
                return;
            }
        }
        ctl_use_builtin_default(0u);
        app_unlock();
    }
}

/* ------------------------------------------------------------- responses */

/* Map a script_store error to the frozen protocol status vocabulary so the PC
 * side never has to know the firmware-internal enum. */
static uint16_t stored_err_from_rc(int rc) {
    switch (rc) {
    case SS_OK:
        return 0u;
    case SS_ERR_VERIFY:
    case SS_ERR_PARAM:
    case SS_ERR_SEQ_STALE:
        return (uint16_t)SVM_VAL_BAD_PKG_FIELD;
    case SS_ERR_NO_SLOT:
        return (uint16_t)ST_ERR_NO_SPACE;
    case SS_ERR_NO_ENTRY:
    case SS_ERR_READBACK:
        return (uint16_t)ST_ERR_BAD_CRC;
    case SS_ERR_FLASH_ERASE:
    case SS_ERR_FLASH_PROG:
    case SS_ERR_FLASH_READ:
        return (uint16_t)ST_ERR_BUSY;
    default:
        return (uint16_t)ST_ERR_BAD_PARAM;
    }
}

static void send_stored(uint16_t frame_seq, uint8_t status, uint8_t slot, uint32_t seq,
                        uint16_t err) {
    uint8_t pl[8];
    pl[0] = status;
    pl[1] = slot;
    proto_put16(&pl[2], (uint16_t)(seq & 0xFFFFu));
    proto_put16(&pl[4], (uint16_t)((seq >> 16) & 0xFFFFu));
    proto_put16(&pl[6], err);
    proto_tx(APP_UART_ESP32, MSG_PKG_STORED, ADDR_ESP32, frame_seq, pl, sizeof(pl));
}

/* ------------------------------------------------------ MSG_PKG_CHUNK     */

static void install_staged_package(uint16_t req_seq) {
    const uint32_t pkg_len = s_stage_total;
    int vrc = pkg_verify(s_stage_buf, pkg_len);
    if (vrc != 0) {
        send_stored(req_seq, 1u, 0xFFu, 0u, (uint16_t)SVM_VAL_BAD_PKG_FIELD);
        return;
    }
    PkgHeader hdr;
    memcpy(&hdr, s_stage_buf, sizeof(hdr));
    const uint32_t seq = hdr.monotonic_seq;

    /* Re-upload of a version that is already stored: report success again. */
    if (app_lock(200) == 0) {
        int32_t existing = script_store_find_seq(&s_store, seq);
        app_unlock();
        if (existing >= 0) {
            send_stored(req_seq, 0u, (uint8_t)existing, seq, 0u);
            return;
        }
    }

    set_flash_busy(1u);
    /* Give the control task one base tick to park the actuator at home before
     * the page erase stalls the flash bus for ~20-40 ms. */
    vTaskDelay(pdMS_TO_TICKS(CONTROL_BASE_PERIOD_MS + 5u));

    /* Hold the state lock across the whole flash transaction: the control task
     * runs with actuators parked in the meantime (see control_tick). */
    int rc = -1;
    int32_t slot = -1;
    if (app_lock(1000) == 0) {
        rc = script_store_write_pkg(&s_store, s_stage_buf, pkg_len, seq, &slot);
        app_unlock();
    }

    set_flash_busy(0u);

    if (rc == SS_OK && slot >= 0) {
        send_stored(req_seq, 0u, (uint8_t)slot, seq, 0u);
    } else {
        send_stored(req_seq, 1u, 0xFFu, seq, stored_err_from_rc(rc));
        app_send_fault_event(EV_FLASH_WRITE_FAIL, 0u, seq, (uint32_t)rc);
    }
}

int pkgops_handle_chunk(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 4u) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_CHUNK, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint16_t total = proto_le16(pl);
    const uint16_t off = proto_le16(&pl[2]);
    const uint16_t dlen = (uint16_t)(len - 4u);

    if (dlen == 0u || total < (PKG_HDR_SIZE + PKG_HMAC_SIZE) || total > PKG_MAX_TOTAL ||
        (uint32_t)off + (uint32_t)dlen > (uint32_t)total) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_CHUNK, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    /* Sequential append only; offset 0 always restarts the staging buffer. */
    if (off == 0u) {
        s_stage_total = total;
        s_stage_received = 0;
    } else if (off != s_stage_received || total != s_stage_total) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_CHUNK, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    memcpy(&s_stage_buf[off], &pl[4], dlen);
    s_stage_received = (uint32_t)off + dlen;

    if (s_stage_received == s_stage_total) {
        install_staged_package(seq);
        s_stage_received = 0;
        s_stage_total = 0;
    }
    return 0;
}

/* ---------------------------------------------------- MSG_PKG_INFO       */

int pkgops_handle_info(int uart, uint16_t seq) {
    (void)uart;
    uint8_t pl[56];
    memset(pl, 0, sizeof(pl));
    uint32_t active_seq = 0;
    uint32_t max_seq = 0;
    if (app_lock(200) == 0) {
        for (uint32_t i = 0; i < SCRIPT_NUM_PAGES; i++) {
            uint8_t *r = &pl[i * 12u];
            r[0] = (uint8_t)i;
            r[1] = s_store.slot[i].commit_ok ? 1u : 0u;
            uint16_t flags = 0;
            if (s_store.slot[i].commit_ok) flags |= 0x0001u;  /* commit_valid  */
            if (s_store.slot[i].confirm_ok) flags |= 0x0002u; /* confirm_valid */
            proto_put16(&r[2], flags);
            proto_put32(&r[4], s_store.slot[i].seq);
            proto_put32(&r[8], 0u); /* reserved */
        }
        active_seq = g_ctl.active_seq;
        max_seq = s_store.max_seq;
        app_unlock();
    }
    proto_put32(&pl[48], active_seq);
    proto_put32(&pl[52], max_seq);
    proto_tx(APP_UART_ESP32, MSG_PKG_INFO, ADDR_ESP32, seq, pl, sizeof(pl));
    return 0;
}

/* ---------------------------------------------------- MSG_PKG_ACTIVATE   */

int pkgops_handle_activate(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 4u) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_ACTIVATE, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint32_t want = proto_le32(pl);
    uint8_t status = ST_ERR_BAD_PARAM;
    if (app_lock(300) == 0) {
        int32_t slot = script_store_find_seq(&s_store, want);
        if (slot >= 0 && s_store.slot[slot].commit_ok) {
            const uint8_t *pkg = pkg_ops_pkg_ptr(slot);
            const uint8_t trial = (s_store.slot[slot].confirm_word == (uint16_t)CONFIRM_MAGIC)
                                      ? 0u
                                      : 1u;
            if (pkg != 0 && pkg_verify(pkg, s_store.slot[slot].pkg_len) == 0 &&
                ctl_activate(pkg, s_store.slot[slot].pkg_len, want, (uint32_t)slot,
                             trial) == 0) {
                status = ST_OK;
            }
        }
        app_unlock();
    }
    proto_send_ack(APP_UART_ESP32, MSG_PKG_ACTIVATE, seq, status);
    return 0;
}

/* ----------------------------------------------------- MSG_PKG_CONFIRM   */

int pkgops_handle_confirm(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 4u) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_CONFIRM, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint32_t want = proto_le32(pl);
    uint8_t status = ST_ERR_BAD_PARAM;
    if (app_lock(300) == 0) {
        int32_t slot = script_store_find_seq(&s_store, want);
        if (slot >= 0 && s_store.slot[slot].commit_ok) {
            if (script_store_confirm(&s_store, want) == SS_OK) {
                if (g_ctl.active_seq == want) g_ctl.active_is_trial = 0u;
                status = ST_OK;
            }
        }
        app_unlock();
    }
    proto_send_ack(APP_UART_ESP32, MSG_PKG_CONFIRM, seq, status);
    return 0;
}

/* ---------------------------------------------------- MSG_PKG_ROLLBACK   */

int pkgops_handle_rollback(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    const uint32_t reason = (len >= 4u) ? proto_le32(pl) : 0u;
    uint32_t rolled_seq = 0;
    uint32_t cnt = 0;
    if (app_lock(300) == 0) {
        ctl_rollback_locked(reason);
        rolled_seq = g_ctl.active_seq;
        cnt = g_ctl.rollback_cnt;
        app_unlock();
    }
    app_send_fault_event(EV_ROLLBACK_CMD, (uint16_t)cnt, rolled_seq, reason);
    proto_send_ack(APP_UART_ESP32, MSG_PKG_ROLLBACK, seq, ST_OK);
    return 0;
}

/* ------------------------------------------------------ MSG_PKG_SHADOW   */

int pkgops_handle_shadow(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 1u) {
        proto_send_ack(APP_UART_ESP32, MSG_PKG_SHADOW, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    uint8_t status = ST_OK;
    if (len >= 4u && app_lock(300) == 0) {
        /* Explicit shadow trial of an uploaded package identified by monotonic_seq */
        const uint32_t want = proto_le32(pl);
        int32_t slot = script_store_find_seq(&s_store, want);
        if (slot >= 0 && s_store.slot[slot].commit_ok) {
            const uint8_t *pkg = pkg_ops_pkg_ptr(slot);
            if (pkg != 0 && pkg_verify(pkg, s_store.slot[slot].pkg_len) == 0 &&
                ctl_set_shadow_pkg(pkg, s_store.slot[slot].pkg_len, want) == 0) {
                status = ST_OK;
            } else {
                status = ST_ERR_BAD_PARAM;
            }
        } else {
            status = ST_ERR_BAD_PARAM;
        }
        app_unlock();
    } else if (app_lock(300) == 0) {
        if (ctl_set_shadow(pl[0] ? 1u : 0u) != 0) status = ST_ERR_BAD_PARAM;
        app_unlock();
    }
    proto_send_ack(APP_UART_ESP32, MSG_PKG_SHADOW, seq, status);
    return 0;
}
