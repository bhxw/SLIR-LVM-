/* Internal (not on the frozen wire ABI) helpers shared by the firmware modules:
 * frame sizes, TX helpers and the per-message handler entry points.
 */
#ifndef APP_PROTO_H
#define APP_PROTO_H

#include <stdint.h>

#include "safevm_compat.h"

/* Inner frame: 10 B header + payload + 2 B CRC16 = 12 + len (<= 524). */
#define INNER_HDR_SIZE 10u
#define INNER_FRAME_MAX (INNER_HDR_SIZE + MAX_PAYLOAD + 2u)
/* Worst-case COBS expansion: one code byte per 254 data bytes + 1. */
#define COBS_MAX_LEN (INNER_FRAME_MAX + (INNER_FRAME_MAX / 254u) + 2u)

/* ------------------------------------------------------------- TX helpers */

/* Build + COBS encode + transmit one inner frame on the given UART.
 * Must only be called from the comm task. */
void proto_tx(int uart, uint8_t type, uint8_t dst, uint16_t seq, const void *payload,
              uint16_t len);

/* MSG_ACK / MSG_NACK with the frozen 4-byte '<BHB' payload. */
void proto_send_ack(int uart, uint8_t req_type, uint16_t req_seq, uint8_t status);
void proto_send_nack(int uart, uint8_t req_type, uint16_t req_seq, uint8_t status);

/* ------------------------------------------------------- message handlers */

/* Each handler returns 0 when it produced a response. */
int pkgops_handle_chunk(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int pkgops_handle_info(int uart, uint16_t seq);
int pkgops_handle_activate(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int pkgops_handle_confirm(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int pkgops_handle_rollback(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int pkgops_handle_shadow(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);

int vmtest_handle_load_raw(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int vmtest_handle_test_run(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);
int vmtest_handle_test_run_full(int uart, uint16_t seq, const uint8_t *pl, uint16_t len);

/* ------------------------------------------------------------- LE helpers */

static inline uint16_t proto_le16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static inline uint32_t proto_le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static inline void proto_put16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
}

static inline void proto_put32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

#endif /* APP_PROTO_H */
