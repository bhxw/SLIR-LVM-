/* Minimal pure C99 SHA-256, HMAC-SHA256 and IEEE CRC32 — FROZEN CONTRACT.
 * Implement in trustlogic/runtime_c/src/crypto_mini.c. Zero malloc, no external libs.
 */
#ifndef CRYPTO_MINI_H
#define CRYPTO_MINI_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

uint32_t crc32_ieee(const uint8_t *data, size_t len);
void sha256_digest(const uint8_t *data, size_t len, uint8_t out32[32]);
void hmac_sha256(const uint8_t *key, size_t key_len,
                 const uint8_t *msg, size_t msg_len, uint8_t out32[32]);
int const_time_eq(const uint8_t *a, const uint8_t *b, size_t n); /* 1 equal, 0 different */

#ifdef __cplusplus
}
#endif
#endif
