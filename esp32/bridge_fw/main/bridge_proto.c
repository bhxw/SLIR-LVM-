/* Inner frame codec + mutex-protected UART transmit. */
#include "bridge_proto.h"

#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

#include "driver/uart.h"
#include "esp_log.h"
#include "proto.h"          /* shared cobs_encode/cobs_decode/crc16_ccitt_false */
#include "safevm_abi.h"     /* ADDR_*, MSG_ACK, MSG_NACK, MAX_PAYLOAD */

static const char *TAG = "tl_proto";

static SemaphoreHandle_t s_tx_mutex[TL_NUM_UARTS];
static bool s_tx_ready;

void tl_parser_reset(tl_parser_t *p)
{
    if (p == NULL) {
        return;
    }
    p->block_len = 0;
}

static int tl_parse_inner(tl_parser_t *p, tl_frame_t *out)
{
    if (p->block_len == 0) {
        return 0;
    }
    size_t inner_len = cobs_decode(p->block, p->block_len, p->inner);
    p->block_len = 0;
    if (inner_len < TL_FRAME_HDR_LEN + 2u) {
        p->frames_err++;
        return 0;
    }
    if (inner_len > TL_MAX_INNER) {
        p->frames_err++;
        return 0;
    }
    if (p->inner[0] != TL_FRAME_BYTE0 || p->inner[1] != TL_FRAME_BYTE1) {
        /* Plain text log line or line noise - ignore quietly (the PC side
         * filters the same way). */
        return 0;
    }
    if (p->inner[2] != TL_PROTO_VER) {
        p->frames_err++;
        return 0;
    }
    uint16_t payload_len = (uint16_t)(p->inner[8] | ((uint16_t)p->inner[9] << 8));
    if (payload_len > TL_MAX_PAYLOAD || (size_t)payload_len + 12u != inner_len) {
        p->frames_err++;
        return 0;
    }
    size_t crc_off = 10u + payload_len;
    uint16_t want_crc = (uint16_t)(p->inner[crc_off] | ((uint16_t)p->inner[crc_off + 1] << 8));
    uint16_t got_crc = crc16_ccitt_false(p->inner, crc_off);
    if (want_crc != got_crc) {
        p->frames_err++;
        return 0;
    }

    out->src = p->inner[3];
    out->dst = p->inner[4];
    out->type = p->inner[5];
    out->seq = (uint16_t)(p->inner[6] | ((uint16_t)p->inner[7] << 8));
    out->payload_len = payload_len;
    out->raw = p->inner;
    out->raw_len = (uint16_t)inner_len;
    out->payload = &p->inner[10];
    p->frames_ok++;
    return 1;
}

int tl_parser_push(tl_parser_t *p, uint8_t byte, tl_frame_t *out)
{
    if (byte == 0x00u) {
        return tl_parse_inner(p, out);
    }
    if (p->block_len >= (uint16_t)sizeof(p->block)) {
        /* Runaway garbage without a delimiter: drop the partial block. */
        p->block_len = 0;
        p->overflows++;
        return 0;
    }
    p->block[p->block_len++] = byte;
    return 0;
}

size_t tl_rewire_inner(uint8_t *out, size_t out_cap, const uint8_t *inner,
                       uint16_t inner_len)
{
    if (out == NULL || inner == NULL || inner_len < 12u || inner_len > TL_MAX_INNER) {
        return 0;
    }
    if (out_cap < (size_t)TL_MAX_COBS + 1u) {
        return 0;
    }
    size_t cobs_len = cobs_encode(inner, inner_len, out);
    out[cobs_len] = 0x00u;
    return cobs_len + 1u;
}

size_t tl_build_wire(uint8_t *out, size_t out_cap, uint8_t src, uint8_t dst,
                     uint8_t type, uint16_t seq, const uint8_t *payload,
                     uint16_t payload_len)
{
    if (out == NULL || out_cap < (size_t)TL_MAX_COBS + 1u) {
        return 0;
    }
    if (payload_len > TL_MAX_PAYLOAD || (payload_len > 0u && payload == NULL)) {
        return 0;
    }
    uint8_t inner[TL_MAX_INNER];
    size_t off = 0;
    inner[off++] = (uint8_t)TL_FRAME_BYTE0;
    inner[off++] = (uint8_t)TL_FRAME_BYTE1;
    inner[off++] = (uint8_t)TL_PROTO_VER;
    inner[off++] = src;
    inner[off++] = dst;
    inner[off++] = type;
    inner[off++] = (uint8_t)(seq & 0xFFu);
    inner[off++] = (uint8_t)((seq >> 8) & 0xFFu);
    inner[off++] = (uint8_t)(payload_len & 0xFFu);
    inner[off++] = (uint8_t)((payload_len >> 8) & 0xFFu);
    if (payload_len > 0u) {
        memcpy(&inner[off], payload, payload_len);
        off += payload_len;
    }
    uint16_t crc = crc16_ccitt_false(inner, off);
    inner[off++] = (uint8_t)(crc & 0xFFu);
    inner[off++] = (uint8_t)((crc >> 8) & 0xFFu);

    size_t cobs_len = cobs_encode(inner, off, out);
    out[cobs_len] = 0x00u;
    return cobs_len + 1u;
}

bool tl_tx_init(void)
{
    if (s_tx_ready) {
        return true;
    }
    for (int i = 0; i < TL_NUM_UARTS; i++) {
        s_tx_mutex[i] = xSemaphoreCreateMutex();
        if (s_tx_mutex[i] == NULL) {
            ESP_LOGE(TAG, "tx mutex alloc failed for uart %d", i);
            return false;
        }
    }
    s_tx_ready = true;
    return true;
}

int tl_tx_wire(int uart_num, const uint8_t *wire, size_t wire_len)
{
    if (!s_tx_ready || uart_num < 0 || uart_num >= TL_NUM_UARTS) {
        return -1;
    }
    if (wire == NULL || wire_len == 0u) {
        return -1;
    }
    if (xSemaphoreTake(s_tx_mutex[uart_num], pdMS_TO_TICKS(500)) != pdTRUE) {
        return -1;
    }
    int written = uart_write_bytes((uart_port_t)uart_num, wire, wire_len);
    (void)xSemaphoreGive(s_tx_mutex[uart_num]);
    return written;
}

static int tl_tx_inner_raw(int uart_num, uint8_t *inner, uint16_t inner_len)
{
    uint8_t wire[TL_MAX_COBS + 1];
    size_t n = tl_rewire_inner(wire, sizeof(wire), inner, inner_len);
    if (n == 0u) {
        return -1;
    }
    return tl_tx_wire(uart_num, wire, n);
}

int tl_tx_frame(int uart_num, uint8_t src, uint8_t dst, uint8_t type, uint16_t seq,
                const uint8_t *payload, uint16_t payload_len)
{
    uint8_t wire[TL_MAX_COBS + 1];
    size_t n = tl_build_wire(wire, sizeof(wire), src, dst, type, seq, payload, payload_len);
    if (n == 0u) {
        return -1;
    }
    return tl_tx_wire(uart_num, wire, n);
}

int tl_tx_ack(int uart_num, uint8_t dst, uint8_t msg_type, uint16_t seq, uint8_t status)
{
    /* Frozen MSG_ACK payload: [ack_type u8, ack_seq u16 LE, status u8] (4 bytes). */
    uint8_t p[4];
    p[0] = msg_type;
    p[1] = (uint8_t)(seq & 0xFFu);
    p[2] = (uint8_t)((seq >> 8) & 0xFFu);
    p[3] = status;
    return tl_tx_frame(uart_num, (uint8_t)ADDR_ESP32, dst, (uint8_t)MSG_ACK, seq, p, 4);
}

/* Kept for potential direct raw-inner forwarding helpers. */
int tl_tx_forward_inner(int uart_num, const uint8_t *inner, uint16_t inner_len)
{
    uint8_t inner_copy[TL_MAX_INNER];
    if (inner == NULL || inner_len > TL_MAX_INNER) {
        return -1;
    }
    memcpy(inner_copy, inner, inner_len);
    return tl_tx_inner_raw(uart_num, inner_copy, inner_len);
}
