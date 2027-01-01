/* Shared COBS + CRC16-CCITT-FALSE + inner frame helpers used by STM32, ESP32 and host tests. */
#ifndef TRUSTLOGIC_PROTO_H
#define TRUSTLOGIC_PROTO_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

size_t cobs_encode(const uint8_t *input, size_t length, uint8_t *output);
/* Returns decoded length on success, 0 on malformed input (length must be >0). */
size_t cobs_decode(const uint8_t *input, size_t length, uint8_t *output);
uint16_t crc16_ccitt_false(const uint8_t *data, size_t len);

#ifdef __cplusplus
}
#endif
#endif
