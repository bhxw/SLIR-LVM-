/* Host unit test for the ESP32 bridge inner-frame codec.
 *
 * Compiled with MinGW gcc against the REAL bridge_proto.c plus the shared
 * runtime_c/proto/cobs.c + crc16.c, so this exercises the exact code that runs
 * on the ESP32-S3.  For every case the program prints:
 *
 *   CASE <i> <src> <dst> <type> <seq> <payload-hex>
 *   WIRE <i> <wire-hex>
 *   ROUNDTRIP <i> ok|FAIL
 *
 * run_host_tests.py rebuilds the expected wire bytes with the frozen Python
 * reference (trustlogic/wire/frame.py) and diffs them byte for byte.
 */
#include <stdio.h>
#include <string.h>

#include "bridge_proto.h"
#include "driver/uart.h"
#include "proto.h"
#include "safevm_abi.h"

uint8_t tl_shim_uart_last[2048];
size_t tl_shim_uart_last_len;
int tl_shim_uart_write_calls;

int uart_write_bytes(uart_port_t uart_num, const void *src, size_t size)
{
    (void)uart_num;
    if (size > sizeof(tl_shim_uart_last)) {
        return -1;
    }
    memcpy(tl_shim_uart_last, src, size);
    tl_shim_uart_last_len = size;
    tl_shim_uart_write_calls++;
    return (int)size;
}

static void print_hex(const uint8_t *data, size_t len)
{
    for (size_t i = 0; i < len; i++) {
        printf("%02x", data[i]);
    }
}

/* Deterministic payload: mixes 0x00 runs (COBS overhead), 0xff runs and ramps so
 * the delimiter handling, code-byte insertion and 254-byte COBS blocks are all
 * covered. */
static void make_payload(uint8_t *out, uint16_t len, uint32_t seed)
{
    for (uint16_t i = 0; i < len; i++) {
        uint32_t v = (uint32_t)i + seed;
        if ((i % 17u) == 0u) {
            out[i] = 0x00;
        } else if ((i % 29u) == 0u) {
            out[i] = 0xFF;
        } else {
            out[i] = (uint8_t)(v * 31u + 7u);
        }
    }
}

struct test_case {
    uint8_t src;
    uint8_t dst;
    uint8_t type;
    uint16_t seq;
    uint16_t len;
};

int main(void)
{
    static const struct test_case cases[] = {
        { ADDR_ESP32, ADDR_HOST, BR_PONG, 0x0000, 0 },     /* empty payload */
        { ADDR_ESP32, ADDR_HOST, MSG_ACK, 0x0001, 4 },     /* ACK layout */
        { ADDR_HOST, ADDR_ESP32, BR_PING, 0x00FF, 1 },
        { ADDR_ESP32, ADDR_STM32_A, MSG_TELEMETRY, 0x1234, 64 },
        { ADDR_STM32_B, ADDR_HOST, MSG_TEST_RESULT, 0xBEEF, 204 },
        { ADDR_ESP32, ADDR_HOST, BR_FLASH_RESULT, 0xFFFF, 32 }, /* BrFlashResult */
        { ADDR_HOST, ADDR_STM32_A, MSG_PKG_CHUNK, 0x0102, 254 },
        { ADDR_HOST, ADDR_BROADCAST, MSG_TEST_INPUT, 0x0304, 255 },
        { ADDR_ESP32, ADDR_HOST, 0x50, 0x0506, 484 }, /* audio uplink frame */
        { ADDR_ESP32, ADDR_HOST, 0x51, 0x0708, 512 }, /* max payload */
    };
    const size_t ncases = sizeof(cases) / sizeof(cases[0]);
    uint8_t payload[TL_MAX_PAYLOAD];
    int failures = 0;

    if (!tl_tx_init()) {
        printf("FAIL init\n");
        return 2;
    }

    for (size_t i = 0; i < ncases; i++) {
        const struct test_case *tc = &cases[i];
        make_payload(payload, tc->len, (uint32_t)(i * 101u + 3u));
        printf("CASE %u %u %u %u %u ", (unsigned)i, (unsigned)tc->src,
               (unsigned)tc->dst, (unsigned)tc->type, (unsigned)tc->seq);
        print_hex(payload, tc->len);
        printf("\n");

        tl_shim_uart_last_len = 0;
        int sent = tl_tx_frame(0, tc->src, tc->dst, tc->type, tc->seq, payload, tc->len);
        if (sent != (int)tl_shim_uart_last_len || tl_shim_uart_last_len == 0u) {
            printf("WIRE %u SEND_FAIL\n", (unsigned)i);
            failures++;
            continue;
        }
        printf("WIRE %u ", (unsigned)i);
        print_hex(tl_shim_uart_last, tl_shim_uart_last_len);
        printf("\n");

        /* Round trip: the codec must parse back to exactly the same fields. */
        tl_parser_t parser;
        tl_frame_t frame;
        int got = 0;
        int ok = 1;
        memset(&parser, 0, sizeof(parser));
        for (size_t j = 0; j < tl_shim_uart_last_len; j++) {
            if (tl_parser_push(&parser, tl_shim_uart_last[j], &frame)) {
                got = 1;
                ok = (frame.src == tc->src) && (frame.dst == tc->dst) &&
                     (frame.type == tc->type) && (frame.seq == tc->seq) &&
                     (frame.payload_len == tc->len) &&
                     (memcmp(frame.payload, payload, tc->len) == 0) &&
                     (frame.raw_len == (uint16_t)(12u + tc->len));
            }
        }
        if (!got || !ok || parser.frames_ok != 1u || parser.frames_err != 0u) {
            printf("ROUNDTRIP %u FAIL\n", (unsigned)i);
            failures++;
        } else {
            printf("ROUNDTRIP %u ok\n", (unsigned)i);
        }
    }

    /* Frozen MSG_ACK payload layout: [ack_type, seq_lo, seq_hi, status]. */
    tl_tx_ack(0, ADDR_HOST, MSG_ACK, 0x1234, 7);
    {
        tl_parser_t parser;
        tl_frame_t frame;
        int got = 0;
        memset(&parser, 0, sizeof(parser));
        for (size_t j = 0; j < tl_shim_uart_last_len; j++) {
            if (tl_parser_push(&parser, tl_shim_uart_last[j], &frame)) {
                got = 1;
            }
        }
        int ok = got && frame.type == MSG_ACK && frame.seq == 0x1234 &&
                 frame.payload_len == 4 && frame.payload[0] == MSG_ACK &&
                 frame.payload[1] == 0x34 && frame.payload[2] == 0x12 &&
                 frame.payload[3] == 7 && frame.dst == ADDR_HOST &&
                 frame.src == ADDR_ESP32;
        printf("ACK_LAYOUT %s\n", ok ? "ok" : "FAIL");
        if (!ok) {
            failures++;
        }
    }

    /* A single corrupted byte must be rejected (CRC gate), never accepted. */
    make_payload(payload, 32, 9);
    tl_tx_frame(0, ADDR_ESP32, ADDR_HOST, MSG_PONG, 0x55AA, payload, 32);
    {
        tl_parser_t parser;
        tl_frame_t frame;
        int got = 0;
        tl_shim_uart_last[5] ^= 0x5A; /* flip a type/payload byte */
        memset(&parser, 0, sizeof(parser));
        for (size_t j = 0; j < tl_shim_uart_last_len; j++) {
            if (tl_parser_push(&parser, tl_shim_uart_last[j], &frame)) {
                got = 1;
            }
        }
        int ok = (got == 0) && (parser.frames_err >= 1u);
        printf("BAD_CRC_REJECTED %s\n", ok ? "ok" : "FAIL");
        if (!ok) {
            failures++;
        }
    }

    printf("SUMMARY cases=%u failures=%d\n", (unsigned)ncases, failures);
    return failures == 0 ? 0 : 1;
}
