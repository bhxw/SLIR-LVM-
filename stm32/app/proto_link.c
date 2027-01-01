/* Wire protocol link layer: COBS framing, CRC16 validation, message dispatch,
 * the TX queue drained by comm_task, and periodic telemetry / APP_HELLO.
 *
 * Inner frame (little endian), frozen by spec/wire_and_semantics.md S1:
 *   [0]=0x54 [1]=0x4C [2]=ver [3]=src [4]=dst [5]=type [6..7]=seq [8..9]=len
 *   [10..10+len-1]=payload [..]=crc16_ccitt_false(frame[0:10+len]) u16 LE
 * On the wire: COBS(inner) followed by one 0x00 delimiter.
 */
#include <string.h>

#include "app_state.h"
#include "app_proto.h"
#include "board.h"
#include "crypto_mini.h"
#include "fault.h"
#include "proto.h"
#include "user_hook.h"

QueueHandle_t g_tx_queue;

#define COMM_POLL_MS 5u

static uint8_t s_tx_frame[INNER_FRAME_MAX];
static uint8_t s_cobs[COBS_MAX_LEN + 1u];

/* Per-UART streaming COBS assembly state: must persist across 5 ms poll slices,
 * otherwise any frame spanning a poll boundary gets overwritten from index 0. */
typedef struct {
    uint8_t buf[INNER_FRAME_MAX];
    size_t idx;
    uint8_t dropping; /* true after oversize until next 0x00 delimiter */
} rx_assembly_t;

static rx_assembly_t s_asm_esp32;
static rx_assembly_t s_asm_peer;
static SemaphoreHandle_t s_tx_mutex;

static uint16_t s_tx_seq;
static uint32_t s_hello_seq;
static uint32_t s_hello_next_ms;
static uint32_t s_telem_next_ms;
static uint32_t s_err_frame_cnt;

/* ------------------------------------------------------------------- TX   */

void proto_tx(int uart, uint8_t type, uint8_t dst, uint16_t seq, const void *payload,
              uint16_t len) {
    if (len > MAX_PAYLOAD) return;
    if (s_tx_mutex != NULL) {
        if (xSemaphoreTake(s_tx_mutex, pdMS_TO_TICKS(250u)) != pdTRUE) return;
    }
    const uint16_t total = (uint16_t)(INNER_HDR_SIZE + len + 2u);

    s_tx_frame[0] = (uint8_t)FRAME_BYTE0;
    s_tx_frame[1] = (uint8_t)FRAME_BYTE1;
    s_tx_frame[2] = (uint8_t)PROTO_VER;
    s_tx_frame[3] = (uint8_t)NODE_ADDR;
    s_tx_frame[4] = dst;
    s_tx_frame[5] = type;
    proto_put16(&s_tx_frame[6], seq);
    proto_put16(&s_tx_frame[8], len);
    if (len != 0u && payload != 0) memcpy(&s_tx_frame[INNER_HDR_SIZE], payload, len);
    const uint16_t crc = crc16_ccitt_false(s_tx_frame, (size_t)(INNER_HDR_SIZE + len));
    proto_put16(&s_tx_frame[INNER_HDR_SIZE + len], crc);

    const size_t enc = cobs_encode(s_tx_frame, total, s_cobs);
    if (enc + 1u <= sizeof(s_cobs)) {
        s_cobs[enc] = 0x00u; /* frame delimiter */
        (void)board_uart_tx((uint8_t)uart, s_cobs, (uint16_t)(enc + 1u));
    }
    if (s_tx_mutex != NULL) {
        (void)xSemaphoreGive(s_tx_mutex);
    }
}

void proto_send_ack(int uart, uint8_t req_type, uint16_t req_seq, uint8_t status) {
    uint8_t pl[4];
    pl[0] = req_type;
    proto_put16(&pl[1], req_seq);
    pl[3] = status;
    proto_tx(uart, MSG_ACK, ADDR_ESP32, req_seq, pl, sizeof(pl));
}

void proto_send_nack(int uart, uint8_t req_type, uint16_t req_seq, uint8_t status) {
    uint8_t pl[4];
    pl[0] = req_type;
    proto_put16(&pl[1], req_seq);
    pl[3] = status;
    proto_tx(uart, MSG_NACK, ADDR_ESP32, req_seq, pl, sizeof(pl));
}

/* ------------------------------------------------------------- TX queue   */

int app_send_frame(uint8_t uart, uint8_t type, uint8_t dst, uint16_t seq,
                   const void *payload, uint16_t len) {
    if (g_tx_queue == 0 || len > TX_ITEM_PAYLOAD) return -1;
    tx_item_t it;
    memset(&it, 0, sizeof(it));
    it.uart = uart;
    it.type = type;
    it.dst = dst;
    it.len = (uint8_t)len;
    it.seq = seq;
    if (len != 0u && payload != 0) memcpy(it.payload, payload, len);
    return (xQueueSend(g_tx_queue, &it, 0) == pdTRUE) ? 0 : -2;
}

void proto_flush_tx(void) {
    if (g_tx_queue == 0) return;
    tx_item_t it;
    while (xQueueReceive(g_tx_queue, &it, 0) == pdTRUE) {
        proto_tx(it.uart, it.type, it.dst, it.seq, it.payload, it.len);
    }
}

void app_send_fault_event(uint16_t err_code, uint16_t fault_cnt, uint32_t seq,
                          uint32_t detail) {
    uint8_t pl[12];
    proto_put16(&pl[0], err_code);
    proto_put16(&pl[2], fault_cnt);
    proto_put32(&pl[4], seq);
    proto_put32(&pl[8], detail);
    (void)app_send_frame(APP_UART_ESP32, MSG_FAULT_EVENT, ADDR_ESP32, 0u, pl,
                         sizeof(pl));
}

/* --------------------------------------------------------------- TX helpers */

static void send_pong(int uart, uint8_t dst, uint16_t seq) {
    uint8_t pl[16];
    pl[0] = (uint8_t)NODE_PKG_ID;
    pl[1] = (uint8_t)PROTO_VER;
    proto_put16(&pl[2], (uint16_t)ABI_VERSION);
    proto_put32(&pl[4], board_uptime_ms());
    proto_put32(&pl[8], (uint32_t)TRUSTLOGIC_BUILD_ID);
    proto_put32(&pl[12], board_reset_cause());
    proto_tx(uart, MSG_PONG, dst, seq, pl, sizeof(pl));
}

/* ------------------------------------------------------------- telemetry  */

static uint16_t telemetry_state_locked(void) {
    if (g_ctl.flash_busy) return TELEM_STATE_SAFE_HOLD;
    if (g_ctl.shadow_enabled) return TELEM_STATE_SHADOW;
    if (g_ctl.test_mode) return TELEM_STATE_TEST;
    return (g_ctl.state == TELEM_STATE_BOOT) ? TELEM_STATE_BOOT : TELEM_STATE_RUN;
}

void proto_send_telemetry(void) {
    TelemetryPayload t;
    InputImage in;
    OutputImage out;
    uint32_t active_seq = 0, confirmed_seq = 0, max_seq = 0;
    uint32_t fault_cnt = 0, reject_cnt = 0, rollback_cnt = 0, last_err = 0;
    uint16_t state = TELEM_STATE_RUN;
    uint16_t flags = 0;
    uint8_t script_active = 0;
    uint8_t shadow_valid = 0;
    uint8_t exec_hook = 0;
    uint8_t shadow_mode = 0;

    app_sensor_snapshot(&in);
    memset(&out, 0, sizeof(out));
    out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;

    if (app_lock(50) == 0) {
        out = g_ctl.shadow_valid ? g_ctl.shadow_out : g_ctl.cur_out;
        state = telemetry_state_locked();
        active_seq = g_ctl.active_seq;
        fault_cnt = g_ctl.vm_fault_cnt;
        reject_cnt = g_ctl.safety.reject_events;
        rollback_cnt = g_ctl.rollback_cnt;
        last_err = g_ctl.last_err;
        script_active = g_ctl.active_loaded;
        shadow_valid = g_ctl.shadow_valid;
        exec_hook = (g_ctl.exec_mode == 1u) ? 1u : 0u;
        shadow_mode = g_ctl.shadow_enabled;
        script_store_t *store = pkg_ops_store();
        if (store != 0) {
            confirmed_seq = store->last_good_seq;
            max_seq = store->max_seq;
        }
        app_unlock();
    }

    if (script_active) flags |= TELEM_FLAG_SCRIPT_ACTIVE;
    if (shadow_valid) flags |= TELEM_FLAG_SHADOW_VALID;
    if (state == TELEM_STATE_TEST) flags |= TELEM_FLAG_TEST_MODE;
    if (exec_hook) flags |= TELEM_FLAG_EXEC_C_HOOK;
    if (g_ctl.flash_busy) flags |= TELEM_FLAG_FLASH_BUSY;
    /* Node A: own MPU is fresh. Node B: mirrored snapshot from node A is fresh. */
    if (g_sensor.mpu_ok) flags |= TELEM_FLAG_PEER_FRESH;
    if (fault_record_present()) flags |= TELEM_FLAG_FAULT_RECORD;
    (void)shadow_mode;

    memset(&t, 0, sizeof(t));
    t.node = (uint8_t)NODE_PKG_ID;
    t.state = (uint8_t)state;
    t.flags = flags;
    t.active_seq = active_seq;
    t.confirmed_seq = confirmed_seq;
    t.max_seq = max_seq;
    t.uptime_ms = board_uptime_ms();
    t.mpu_pitch_cdeg = in.pitch_cdeg;
    t.mpu_roll_cdeg = in.roll_cdeg;
    t.mpu_acc_mg = in.acc_mg;
    t.out_servo1_cdeg = out.servo1_cdeg;
    t.out_servo2_cdeg = out.servo2_cdeg;
    t.out_led_mask = out.led_on_mask | out.led_blink_mask;
    t.out_alarm = out.alarm_level;
    t.vm_fault_cnt = fault_cnt;
    t.safety_reject_cnt = reject_cnt;
    t.rollback_cnt = rollback_cnt;
    t.last_err = (uint16_t)(last_err & 0xFFFFu);
    t.reset_cause = (uint16_t)(board_reset_cause() & 0xFFFFu);
    proto_tx(APP_UART_ESP32, MSG_TELEMETRY, ADDR_ESP32, ++s_tx_seq, &t, sizeof(t));
}

/* ------------------------------------------------------------ dispatch    */

static void reply_ack(int uart, uint8_t type, uint16_t seq, uint8_t status) {
    (void)uart;
    proto_send_ack(APP_UART_ESP32, type, seq, status);
}

static void dispatch(int uart, const uint8_t *frame, size_t flen) {
    if (flen < (INNER_HDR_SIZE + 2u)) {
        s_err_frame_cnt++;
        return;
    }
    const uint8_t src = frame[3];
    const uint8_t dst = frame[4];
    const uint8_t type = frame[5];
    const uint16_t fseq = proto_le16(&frame[6]);
    const uint16_t plen = proto_le16(&frame[8]);
    if (plen > MAX_PAYLOAD) {
        s_err_frame_cnt++;
        return;
    }
    if (flen != (size_t)(INNER_HDR_SIZE + plen + 2u)) {
        s_err_frame_cnt++;
        return;
    }
    const uint16_t crc_want = proto_le16(&frame[INNER_HDR_SIZE + plen]);
    if (crc16_ccitt_false(frame, (size_t)(INNER_HDR_SIZE + plen)) != crc_want) {
        s_err_frame_cnt++;
        return;
    }
    if (dst != (uint8_t)NODE_ADDR && dst != (uint8_t)ADDR_BROADCAST) {
        return; /* not addressed to this node */
    }
    const uint8_t *pl = &frame[INNER_HDR_SIZE];

    switch (type) {
    case MSG_PING:
        send_pong(APP_UART_ESP32, src, fseq);
        break;

    case MSG_PKG_CHUNK:
        (void)pkgops_handle_chunk(uart, fseq, pl, plen);
        break;

    case MSG_PKG_INFO_REQ:
        (void)pkgops_handle_info(uart, fseq);
        break;

    case MSG_PKG_ACTIVATE:
        (void)pkgops_handle_activate(uart, fseq, pl, plen);
        break;

    case MSG_PKG_CONFIRM:
        (void)pkgops_handle_confirm(uart, fseq, pl, plen);
        break;

    case MSG_PKG_ROLLBACK:
        (void)pkgops_handle_rollback(uart, fseq, pl, plen);
        break;

    case MSG_PKG_SHADOW:
        (void)pkgops_handle_shadow(uart, fseq, pl, plen);
        break;

    case MSG_VM_LOAD_RAW:
        (void)vmtest_handle_load_raw(uart, fseq, pl, plen);
        break;

    case MSG_TEST_RUN:
        (void)vmtest_handle_test_run(uart, fseq, pl, plen);
        break;

    case MSG_TEST_RUN_FULL:
        (void)vmtest_handle_test_run_full(uart, fseq, pl, plen);
        break;

    case MSG_TEST_INPUT: {
        if (plen < sizeof(InputImage)) {
            reply_ack(uart, type, fseq, ST_ERR_BAD_PARAM);
            break;
        }
        InputImage f;
        memcpy(&f, pl, sizeof(f));
        if (app_lock(100) == 0) {
            ctl_set_test_input(&f);
            app_unlock();
        }
        reply_ack(uart, type, fseq, ST_OK);
        break;
    }

    case MSG_TEST_MODE: {
        if (plen < 1u) {
            reply_ack(uart, type, fseq, ST_ERR_BAD_PARAM);
            break;
        }
        if (app_lock(100) == 0) {
            ctl_set_test_mode(pl[0] ? 1u : 0u);
            app_unlock();
        }
        reply_ack(uart, type, fseq, ST_OK);
        break;
    }

    case MSG_SET_EXEC_MODE: {
        if (plen < 1u || pl[0] > 1u) {
            reply_ack(uart, type, fseq, ST_ERR_BAD_PARAM);
            break;
        }
        if (app_lock(100) == 0) {
            ctl_set_exec_mode(pl[0]);
            app_unlock();
        }
        reply_ack(uart, type, fseq, ST_OK);
        break;
    }

    case MSG_PEER_INPUT: {
        /* Internal direct link (A -> B): drive node B's shadow input image. */
        if (plen >= sizeof(InputImage)) {
            InputImage f;
            memcpy(&f, pl, sizeof(f));
            sensor_set_peer_input(&f, board_uptime_ms());
        }
        break;
    }

    case MSG_TELEMETRY:
    case MSG_ACK:
    case MSG_NACK:
    case MSG_PONG:
    case MSG_FAULT_EVENT:
        break; /* valid but nothing to do on the node side */

    default:
        proto_send_nack(APP_UART_ESP32, type, fseq, ST_ERR_UNKNOWN_TYPE);
        break;
    }
}

/* --------------------------------------------------------------- RX poll  */

static void poll_one_uart(uart_ring_t *ring, rx_assembly_t *asm_s) {
    uint8_t b;
    while (uart_ring_pop(ring, &b)) {
        if (b == 0x00u) {
            if (asm_s->idx > 0u && !asm_s->dropping) {
                /* cobs_decode() writes strictly behind its read pointer, so the
                 * decode can safely happen in place. */
                size_t n = cobs_decode(asm_s->buf, asm_s->idx, asm_s->buf);
                if (n >= (INNER_HDR_SIZE + 2u) && asm_s->buf[0] == (uint8_t)FRAME_BYTE0 &&
                    asm_s->buf[1] == (uint8_t)FRAME_BYTE1) {
                    dispatch((uint8_t)((ring == board_ring_peer()) ? APP_UART_PEER
                                                                   : APP_UART_ESP32),
                             asm_s->buf, n);
                } else {
                    s_err_frame_cnt++;
                }
            }
            asm_s->idx = 0u;
            asm_s->dropping = 0u;
            continue;
        }
        if (asm_s->dropping) {
            continue;
        }
        if (asm_s->idx < sizeof(asm_s->buf)) {
            asm_s->buf[asm_s->idx++] = b;
        } else {
            asm_s->dropping = 1u; /* oversized segment: drop until next 0x00 */
            s_err_frame_cnt++;
        }
    }
}

void proto_poll(void) {
    poll_one_uart(board_ring_esp32(), &s_asm_esp32);
    poll_one_uart(board_ring_peer(), &s_asm_peer);
}

/* --------------------------------------------------------- housekeeping   */

void proto_housekeeping(uint32_t now_ms) {
    /* APP_HELLO: on boot, announce ourselves to the ESP32 every 500 ms for the
     * first 15 s so a fresh flash is detected without any host command. */
    if (now_ms < HELLO_WINDOW_MS && (int32_t)(now_ms - s_hello_next_ms) >= 0) {
        s_hello_next_ms = now_ms + HELLO_PERIOD_MS;
        send_pong(APP_UART_ESP32, ADDR_ESP32, (uint16_t)(s_hello_seq++ & 0xFFFFu));
    }
    if ((int32_t)(now_ms - s_telem_next_ms) >= 0) {
        s_telem_next_ms = now_ms + TELEMETRY_PERIOD_MS;
        proto_send_telemetry();
    }
}

void proto_init(void) {
    g_tx_queue = xQueueCreate(TX_QUEUE_LEN, sizeof(tx_item_t));
    configASSERT(g_tx_queue != 0);
    s_tx_mutex = xSemaphoreCreateMutex();
    configASSERT(s_tx_mutex != NULL);
    s_asm_esp32.idx = 0u; s_asm_esp32.dropping = 0u;
    s_asm_peer.idx = 0u; s_asm_peer.dropping = 0u;
    s_tx_seq = 0;
    s_hello_seq = 0;
    s_hello_next_ms = 0;
    s_telem_next_ms = TELEMETRY_PERIOD_MS;
    s_err_frame_cnt = 0;
}
