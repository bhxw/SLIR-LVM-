/* TrustLogic inner-frame codec + thread-safe UART transmitter for the ESP32-S3
 * bridge.
 *
 * Wire format (frozen, see spec/wire_and_semantics.md §1):
 *   inner[0] = 0x54 'T', inner[1] = 0x4C 'L', inner[2] = ver (1)
 *   inner[3] = src, inner[4] = dst, inner[5] = type
 *   inner[6..7] = seq (u16 LE), inner[8..9] = len (u16 LE)
 *   inner[10 .. 10+len-1] = payload
 *   inner[10+len .. 10+len+1] = crc16_ccitt_false(inner[0 .. 10+len]) (u16 LE)
 *   on the line: COBS(inner) followed by one 0x00 delimiter.
 *
 * The COBS and CRC16 implementations are the shared ones from
 * runtime_c/proto (compiled in place, single source of truth).
 */
#ifndef TRUSTLOGIC_BRIDGE_PROTO_H
#define TRUSTLOGIC_BRIDGE_PROTO_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define TL_FRAME_BYTE0 0x54u
#define TL_FRAME_BYTE1 0x4Cu
#define TL_PROTO_VER 1u
#define TL_FRAME_HDR_LEN 10u
#define TL_MAX_PAYLOAD 512u
#define TL_MAX_INNER (TL_MAX_PAYLOAD + 12u)
/* COBS worst case: n + ceil(n/254) + 1 */
#define TL_MAX_COBS (TL_MAX_INNER + (TL_MAX_INNER / 254u) + 2u)

/* Number of UARTs managed by the bridge (UART0=PC, UART1=STM32-A, UART2=STM32-B). */
#define TL_NUM_UARTS 3

/* Append-only message ids used by this firmware. The frozen ABI ids live in
 * safevm_abi.h and are never modified; 0x4B/0x4C and 0x50/0x51 are unused
 * there, so they are reserved here for the audio fallback path and diagnostics.
 */
#define TL_BR_AUDIO_CTRL 0x4Bu  /* BR_AUDIO_CTRL  payload [cmd u8, param u8] */
#define TL_BR_GET_LOG 0x4Cu     /* BR_GET_LOG     payload [start u8, count u8] */
#define TL_BR_NRST_NODE 0x4Du   /* BR_NRST_NODE   payload [target u8, hold_ms u8] */
#define TL_MSG_AUDIO_UP 0x50u   /* ESP32 -> PC PCM uplink */
#define TL_MSG_AUDIO_DOWN 0x51u /* PC -> ESP32 PCM downlink */

typedef struct {
    uint8_t src;
    uint8_t dst;
    uint8_t type;
    uint16_t seq;
    uint16_t payload_len;
    const uint8_t *payload; /* points into the parser's inner buffer */
    const uint8_t *raw;     /* whole inner frame (header+payload+CRC) */
    uint16_t raw_len;
} tl_frame_t;

typedef struct {
    uint8_t block[TL_MAX_COBS + 8];
    uint16_t block_len;
    uint8_t inner[TL_MAX_INNER];
    uint32_t frames_ok;
    uint32_t frames_err;
    uint32_t overflows;
} tl_parser_t;

void tl_parser_reset(tl_parser_t *p);

/* Push one received byte.  Returns 1 and fills *out when a complete, CRC-valid
 * frame was assembled (out->raw/out->payload stay valid until the next push). */
int tl_parser_push(tl_parser_t *p, uint8_t byte, tl_frame_t *out);

/* Build COBS(inner) + 0x00 into out (capacity TL_MAX_COBS + 1).
 * Returns the wire length (>0) or 0 on error. */
size_t tl_build_wire(uint8_t *out, size_t out_cap, uint8_t src, uint8_t dst,
                     uint8_t type, uint16_t seq, const uint8_t *payload,
                     uint16_t payload_len);
size_t tl_rewire_inner(uint8_t *out, size_t out_cap, const uint8_t *inner,
                       uint16_t inner_len);

/* Creates the per-UART TX mutexes. Safe to call once from init. */
bool tl_tx_init(void);

/* All UART writes go through these; the per-UART mutex guarantees binary frames
 * from different tasks can never interleave. */
int tl_tx_wire(int uart_num, const uint8_t *wire, size_t wire_len);
int tl_tx_frame(int uart_num, uint8_t src, uint8_t dst, uint8_t type, uint16_t seq,
                const uint8_t *payload, uint16_t payload_len);
/* MSG_ACK / MSG_NACK with the frozen 4-byte payload.
 * The frame header seq always echoes the request seq. */
int tl_tx_ack(int uart_num, uint8_t dst, uint8_t msg_type, uint16_t seq, uint8_t status);

/* Re-emit an already validated inner frame (used for UART1/2 -> UART0 and
 * UART0 -> UART1/2 transparent forwarding, byte-for-byte unchanged). */
int tl_tx_forward_inner(int uart_num, const uint8_t *inner, uint16_t inner_len);

#endif /* TRUSTLOGIC_BRIDGE_PROTO_H */
