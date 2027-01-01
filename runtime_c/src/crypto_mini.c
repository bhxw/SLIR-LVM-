/* Minimal pure C99 cryptography for SafeVM packages — FROZEN CONTRACT.
 *
 *  - SHA-256 (FIPS 180-4), streaming context so arbitrarily long messages can
 *    be hashed without ever copying the whole message.
 *  - HMAC-SHA-256 (RFC 2104 / FIPS 198-1), any key length, any message length.
 *  - IEEE 802.3 CRC-32 (reflected polynomial 0xEDB88320, init/xorout 0xFFFFFFFF)
 *    bitwise (no 1 KiB table) so the Cortex-M3 flash cost stays tiny.
 *  - const_time_eq for HMAC tag comparison.
 *
 * Zero malloc, no external libraries, no unaligned pointer casts (all word
 * loads/stores are assembled byte-wise, so it is safe on Cortex-M0/M3/M4 too).
 */
#include <string.h>

#include "crypto_mini.h"

typedef struct {
    uint32_t h[8];
    uint64_t bits;  /* total message length in bits */
    uint8_t buf[64];
    uint32_t buflen; /* bytes pending in buf, 0..63 */
} Sha256Ctx;

static const uint32_t SHA256_K[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u, 0x3956c25bu,
    0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u, 0xd807aa98u, 0x12835b01u,
    0x243185beu, 0x550c7dc3u, 0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u,
    0xc19bf174u, 0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
    0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau, 0x983e5152u,
    0xa831c66du, 0xb00327c8u, 0xbf597fc7u, 0xc6e00bf3u, 0xd5a79147u,
    0x06ca6351u, 0x14292967u, 0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu,
    0x53380d13u, 0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
    0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u, 0xd192e819u,
    0xd6990624u, 0xf40e3585u, 0x106aa070u, 0x19a4c116u, 0x1e376c08u,
    0x2748774cu, 0x34b0bcb5u, 0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu,
    0x682e6ff3u, 0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
    0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u};

static uint32_t rotr32(uint32_t x, unsigned int n)
{
    return (uint32_t)((x >> n) | (x << (32u - n)));
}

static uint32_t rd_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static void wr_be32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
}

static void sha256_compress(Sha256Ctx *ctx, const uint8_t *block)
{
    uint32_t w[64];
    uint32_t a, b, c, d, e, f, g, h;
    int i;

    for (i = 0; i < 16; i++) {
        w[i] = rd_be32(block + (size_t)i * 4u);
    }
    for (i = 16; i < 64; i++) {
        uint32_t s0 = rotr32(w[i - 15], 7) ^ rotr32(w[i - 15], 18) ^
                      (w[i - 15] >> 3);
        uint32_t s1 = rotr32(w[i - 2], 17) ^ rotr32(w[i - 2], 19) ^
                      (w[i - 2] >> 10);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }

    a = ctx->h[0];
    b = ctx->h[1];
    c = ctx->h[2];
    d = ctx->h[3];
    e = ctx->h[4];
    f = ctx->h[5];
    g = ctx->h[6];
    h = ctx->h[7];

    for (i = 0; i < 64; i++) {
        uint32_t S1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        uint32_t t1 = h + S1 + ch + SHA256_K[i] + w[i];
        uint32_t S0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint32_t t2 = S0 + maj;

        h = g;
        g = f;
        f = e;
        e = d + t1;
        d = c;
        c = b;
        b = a;
        a = t1 + t2;
    }

    ctx->h[0] += a;
    ctx->h[1] += b;
    ctx->h[2] += c;
    ctx->h[3] += d;
    ctx->h[4] += e;
    ctx->h[5] += f;
    ctx->h[6] += g;
    ctx->h[7] += h;
}

static void sha256_init(Sha256Ctx *ctx)
{
    ctx->h[0] = 0x6a09e667u;
    ctx->h[1] = 0xbb67ae85u;
    ctx->h[2] = 0x3c6ef372u;
    ctx->h[3] = 0xa54ff53au;
    ctx->h[4] = 0x510e527fu;
    ctx->h[5] = 0x9b05688cu;
    ctx->h[6] = 0x1f83d9abu;
    ctx->h[7] = 0x5be0cd19u;
    ctx->bits = 0u;
    ctx->buflen = 0u;
    memset(ctx->buf, 0, sizeof(ctx->buf));
}

static void sha256_update(Sha256Ctx *ctx, const uint8_t *data, size_t len)
{
    size_t i = 0;

    if (data == NULL || len == 0u) {
        return;
    }
    ctx->bits += (uint64_t)len * 8u;
    if (ctx->buflen != 0u) {
        while (i < len && ctx->buflen < 64u) {
            ctx->buf[ctx->buflen] = data[i];
            ctx->buflen++;
            i++;
        }
        if (ctx->buflen == 64u) {
            sha256_compress(ctx, ctx->buf);
            ctx->buflen = 0u;
        }
    }
    while (len - i >= 64u) {
        sha256_compress(ctx, data + i);
        i += 64u;
    }
    while (i < len) {
        ctx->buf[ctx->buflen] = data[i];
        ctx->buflen++;
        i++;
    }
}

static void sha256_final(Sha256Ctx *ctx, uint8_t out32[32])
{
    uint64_t bits = ctx->bits;
    uint32_t i;

    /* 0x80 terminator, then zeros until 56 mod 64, then 64-bit big-endian len */
    ctx->buf[ctx->buflen] = 0x80u;
    ctx->buflen++;
    if (ctx->buflen > 56u) {
        while (ctx->buflen < 64u) {
            ctx->buf[ctx->buflen] = 0u;
            ctx->buflen++;
        }
        sha256_compress(ctx, ctx->buf);
        ctx->buflen = 0u;
    }
    while (ctx->buflen < 56u) {
        ctx->buf[ctx->buflen] = 0u;
        ctx->buflen++;
    }
    wr_be32(ctx->buf + 56, (uint32_t)(bits >> 32));
    wr_be32(ctx->buf + 60, (uint32_t)bits);
    sha256_compress(ctx, ctx->buf);

    for (i = 0; i < 8u; i++) {
        wr_be32(out32 + (size_t)i * 4u, ctx->h[i]);
    }
    memset(ctx, 0, sizeof(*ctx));
}

void sha256_digest(const uint8_t *data, size_t len, uint8_t out32[32])
{
    Sha256Ctx ctx;

    if (out32 == NULL) {
        return;
    }
    sha256_init(&ctx);
    if (len != 0u) {
        sha256_update(&ctx, data, len);
    }
    sha256_final(&ctx, out32);
}

void hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *msg,
                 size_t msg_len, uint8_t out32[32])
{
    Sha256Ctx ctx;
    uint8_t kpad[64];
    uint8_t inner[32];
    size_t i;

    if (out32 == NULL) {
        return;
    }

    /* Normalise the key to exactly 64 bytes (hash it first when too long). */
    memset(kpad, 0, sizeof(kpad));
    if (key != NULL && key_len > 64u) {
        sha256_digest(key, key_len, kpad); /* first 32 bytes, rest stays 0 */
    } else if (key != NULL && key_len != 0u) {
        memcpy(kpad, key, key_len);
    }

    /* Inner hash: H((K ^ ipad) || msg).  The pad buffer is transformed in place
     * (K^ipad) and later flipped to (K^opad) to keep the stack footprint down. */
    for (i = 0; i < 64u; i++) {
        kpad[i] ^= 0x36u;
    }
    sha256_init(&ctx);
    sha256_update(&ctx, kpad, 64u);
    if (msg != NULL && msg_len != 0u) {
        sha256_update(&ctx, msg, msg_len);
    }
    sha256_final(&ctx, inner);

    for (i = 0; i < 64u; i++) {
        kpad[i] ^= (uint8_t)(0x36u ^ 0x5Cu); /* (K^0x36) -> (K^0x5C) */
    }
    sha256_init(&ctx);
    sha256_update(&ctx, kpad, 64u);
    sha256_update(&ctx, inner, 32u);
    sha256_final(&ctx, out32);

    memset(kpad, 0, sizeof(kpad));
    memset(inner, 0, sizeof(inner));
}

uint32_t crc32_ieee(const uint8_t *data, size_t len)
{
    uint32_t crc = 0xFFFFFFFFu;
    size_t i;

    if (data == NULL) {
        return 0u;
    }
    for (i = 0; i < len; i++) {
        int b;
        crc ^= (uint32_t)data[i];
        for (b = 0; b < 8; b++) {
            uint32_t mask = 0u - (crc & 1u);
            crc = (crc >> 1) ^ (0xEDB88320u & mask);
        }
    }
    return crc ^ 0xFFFFFFFFu;
}

int const_time_eq(const uint8_t *a, const uint8_t *b, size_t n)
{
    uint8_t diff = 0u;
    size_t i;

    if (n == 0u) {
        return 1;
    }
    if (a == NULL || b == NULL) {
        return 0;
    }
    for (i = 0; i < n; i++) {
        diff = (uint8_t)(diff | (uint8_t)(a[i] ^ b[i]));
    }
    return (diff == 0u) ? 1 : 0;
}
