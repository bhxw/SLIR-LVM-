/* Minimal public-domain style SHA-256 (FIPS 180-4).
 *
 * Why not mbedTLS: ESP-IDF v6 moved to mbedTLS 3.x/4.x where the sha256 context
 * and function names changed more than once.  A ~200 line self-contained
 * implementation removes that API-churn risk completely and costs ~1 KB of
 * flash.  It is *only* used for upload integrity checking, not for any secret.
 */
#ifndef TRUSTLOGIC_SHA256_MINI_H
#define TRUSTLOGIC_SHA256_MINI_H

#include <stddef.h>
#include <stdint.h>

#define SHA256_MINI_DIGEST_LEN 32u

typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t buf[64];
    size_t buflen;
} sha256_ctx_t;

void sha256_init(sha256_ctx_t *ctx);
void sha256_update(sha256_ctx_t *ctx, const void *data, size_t len);
void sha256_final(sha256_ctx_t *ctx, uint8_t out[SHA256_MINI_DIGEST_LEN]);
void sha256_hash(const void *data, size_t len, uint8_t out[SHA256_MINI_DIGEST_LEN]);

/* One-shot self test against the NIST vectors ("", "abc", 448-bit message).
 * Returns 1 on success.  Called once at boot so a broken math path is logged
 * instead of silently accepting uploads. */
int sha256_self_test(void);

#endif /* TRUSTLOGIC_SHA256_MINI_H */
