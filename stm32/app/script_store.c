/* 4-page rotating script store: planner + crash-safe write transactions.
 * Hardware independent on purpose - the identical object file is used by the
 * STM32 firmware and by the MinGW host power-loss test binary.
 */
#include "script_store.h"

#include <string.h>

#include "flash_port.h"

#define SS_PKG_RW_CHUNK 128u /* stack scratch for program/readback granularity */

static const flash_port_t *s_port;
static script_store_verify_fn s_verify;

void script_store_set_verify(script_store_verify_fn fn) { s_verify = fn; }
script_store_verify_fn script_store_get_verify(void) { return s_verify; }

int flash_port_bind(const flash_port_t *port) {
    if (port == 0 || port->read == 0 || port->erase_page == 0 ||
        port->program_halfwords == 0) {
        return -1;
    }
    s_port = port;
    return 0;
}

const flash_port_t *flash_port_current(void) { return s_port; }

/* ------------------------------------------------------------------ helpers */

static uint16_t get_le16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t get_le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void put_le16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
}

static void put_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

static uint32_t crc32_begin(void) { return 0xFFFFFFFFu; }

static uint32_t crc32_update(uint32_t crc, const uint8_t *data, uint32_t len) {
    for (uint32_t i = 0; i < len; i++) {
        crc ^= (uint32_t)data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc >> 1) ^ (0xEDB88320u & (uint32_t)(-(int32_t)(crc & 1u)));
        }
    }
    return crc;
}

static uint32_t crc32_end(uint32_t crc) { return ~crc; }

uint32_t script_store_crc32(const uint8_t *data, uint32_t len) {
    return crc32_end(crc32_update(crc32_begin(), data, len));
}

uint32_t script_store_page_addr(int32_t slot) {
    if (slot < 0 || slot >= (int32_t)SCRIPT_NUM_PAGES) return 0u;
    return SCRIPT_PAGE_ADDR_0 + (uint32_t)slot * SCRIPT_PAGE_SIZE;
}

static const uint8_t *map_at(uint32_t addr) {
    if (s_port == 0 || s_port->map == 0) return 0;
    return s_port->map(addr);
}

/* Structural header check that needs no crypto/validator dependency.
 * Also cross-checks the body CRC32 declared in the header, so bit rot inside
 * the package is detected even before the HMAC/validator callback runs. */
static int pkg_header_ok(const uint8_t *pkg, uint32_t pkg_len) {
    PkgHeader hdr;
    if (pkg_len < PKG_HDR_SIZE + PKG_HMAC_SIZE) return 0;
    if (pkg_len > PKG_MAX_TOTAL) return 0;
    memcpy(&hdr, pkg, sizeof(hdr));
    if (hdr.magic[0] != PKG_MAGIC_BYTE0 || hdr.magic[1] != PKG_MAGIC_BYTE1) return 0;
    if (hdr.format_ver != PKG_FORMAT_VERSION) return 0;
    if (hdr.abi_version != (uint16_t)ABI_VERSION) return 0;
    if (hdr.body_len > PKG_MAX_BODY) return 0;
    if ((uint32_t)hdr.body_len + PKG_HDR_SIZE + PKG_HMAC_SIZE != pkg_len) return 0;
    if (script_store_crc32(pkg + PKG_HDR_SIZE, hdr.body_len) != hdr.body_crc32) return 0;
    return 1;
}

/* Is the whole 1 KiB page still erased (0xFF everywhere)? */
static int page_is_virgin(uint32_t base) {
    uint8_t buf[64];
    for (uint32_t off = 0; off < SCRIPT_PAGE_SIZE; off += sizeof(buf)) {
        if (s_port->read(base + off, buf, sizeof(buf)) != 0) return 0;
        for (size_t i = 0; i < sizeof(buf); i++) {
            if (buf[i] != 0xFFu) return 0;
        }
    }
    return 1;
}

/* --------------------------------------------------------------- scan logic */

int script_store_scan(script_store_t *st) {
    if (st == 0) return -1;
    if (s_port == 0) return -2;

    memset(st->slot, 0, sizeof(st->slot));
    st->max_seq = 0;

    for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
        script_slot_t *s = &st->slot[i];
        uint32_t base = script_store_page_addr(i);
        uint8_t hdr[FLASH_REC_HDR_SIZE];

        s->virgin = 0;
        if (s_port->read(base, hdr, sizeof(hdr)) != 0) {
            s->commit_word = 0xFFFFu;
            s->confirm_word = 0xFFFFu;
            continue;
        }
        s->commit_word = get_le16(hdr + FLASH_REC_COMMIT_OFF);
        s->confirm_word = get_le16(hdr + FLASH_REC_CONFIRM_OFF);
        s->seq = get_le32(hdr + FLASH_REC_SEQ_OFF);
        s->pkg_len = get_le32(hdr + FLASH_REC_LEN_OFF);
        s->pkg_crc32 = get_le32(hdr + FLASH_REC_CRC_OFF);

        if (page_is_virgin(base)) {
            s->virgin = 1;
            continue;
        }
        /* Only a page whose commit_word was programmed last is a candidate. */
        if (s->commit_word != (uint16_t)COMMIT_MAGIC) continue;
        if (s->pkg_len < (PKG_HDR_SIZE + PKG_HMAC_SIZE)) continue;
        if (s->pkg_len > PKG_MAX_TOTAL) continue;
        if (s->pkg_len > (SCRIPT_PAGE_SIZE - FLASH_REC_PKG_OFF)) continue;

        const uint8_t *pkg = map_at(base + FLASH_REC_PKG_OFF);
        if (pkg == 0) continue;
        if (script_store_crc32(pkg, s->pkg_len) != s->pkg_crc32) continue;
        if (!pkg_header_ok(pkg, s->pkg_len)) continue;
        if (s_verify != 0 && s_verify(pkg, s->pkg_len) != 0) continue;

        s->commit_ok = 1;
        if (s->confirm_word == (uint16_t)CONFIRM_MAGIC) s->confirm_ok = 1;
        if (s->seq > st->max_seq) st->max_seq = s->seq;
    }

    /* last_good = highest seq among confirmed (boot fallback target). */
    st->last_good_slot = -1;
    st->last_good_seq = 0;
    for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
        if (!st->slot[i].confirm_ok) continue;
        if (st->last_good_slot < 0 || st->slot[i].seq >= st->last_good_seq) {
            st->last_good_slot = i;
            st->last_good_seq = st->slot[i].seq;
        }
    }
    return 0;
}

int script_store_init(script_store_t *st) {
    if (st == 0) return -1;
    memset(st, 0, sizeof(*st));
    st->active_slot = -1;
    st->last_good_slot = -1;
    return script_store_scan(st);
}

/* ------------------------------------------------------------- slot queries */

int32_t script_store_find_seq(const script_store_t *st, uint32_t seq) {
    if (st == 0) return -1;
    for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
        if (st->slot[i].commit_ok && st->slot[i].seq == seq) return i;
    }
    return -1;
}

int32_t script_store_best_committed(const script_store_t *st) {
    int32_t best = -1;
    uint32_t best_seq = 0;
    if (st == 0) return -1;
    for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
        if (!st->slot[i].commit_ok) continue;
        if (best < 0 || st->slot[i].seq >= best_seq) {
            best = i;
            best_seq = st->slot[i].seq;
        }
    }
    return best;
}

int32_t script_store_best_confirmed(const script_store_t *st) {
    return (st == 0) ? -1 : st->last_good_slot;
}

const uint8_t *script_store_pkg_ptr(const script_store_t *st, int32_t slot) {
    if (st == 0 || slot < 0 || slot >= (int32_t)SCRIPT_NUM_PAGES) return 0;
    return map_at(script_store_page_addr(slot) + FLASH_REC_PKG_OFF);
}

int32_t script_store_pick_write_slot(const script_store_t *st) {
    if (st == 0) return -1;

    /* 1) any virgin page that is neither active nor the last confirmed one. */
    for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
        if (i == st->active_slot || i == st->last_good_slot) continue;
        if (st->slot[i].virgin) return i;
    }

    /* 2) otherwise the *oldest* page among the non-protected ones; a page whose
     *    record never completed (commit_word != 0xC0DE) ranks as seq 0. */
    {
        int32_t best = -1;
        uint32_t best_rank = 0;
        int best_invalid = 0;
        for (int32_t i = 0; i < (int32_t)SCRIPT_NUM_PAGES; i++) {
            if (i == st->active_slot || i == st->last_good_slot) continue;
            int invalid = st->slot[i].commit_ok ? 0 : 1;
            uint32_t rank = st->slot[i].commit_ok ? st->slot[i].seq : 0u;
            if (best < 0 || (invalid && !best_invalid) ||
                ((invalid == best_invalid) && rank < best_rank)) {
                best = i;
                best_rank = rank;
                best_invalid = invalid;
            }
        }
        return best; /* -1 only when every page is protected (refuse!) */
    }
}

/* ------------------------------------------------------------------ confirm */

int script_store_confirm(script_store_t *st, uint32_t seq) {
    if (st == 0 || s_port == 0) return SS_ERR_PARAM;
    int32_t slot = script_store_find_seq(st, seq);
    if (slot < 0) return SS_ERR_NO_ENTRY;
    script_slot_t *s = &st->slot[slot];
    if (!s->commit_ok) return SS_ERR_NO_ENTRY;
    if (s->confirm_word == (uint16_t)CONFIRM_MAGIC) { /* idempotent */
        s->confirm_ok = 1;
        script_store_scan(st);
        return SS_OK;
    }
    if (s->confirm_word != (uint16_t)VIRGIN_U16) return SS_ERR_VERIFY;

    uint32_t addr = script_store_page_addr(slot) + FLASH_REC_CONFIRM_OFF;
    uint8_t cw[2];
    put_le16(cw, (uint16_t)CONFIRM_MAGIC);
    if (s_port->program_halfwords(addr, cw, 1) != 0) return SS_ERR_FLASH_PROG;

    uint8_t rb[2];
    if (s_port->read(addr, rb, sizeof(rb)) != 0) return SS_ERR_FLASH_READ;
    if (get_le16(rb) != (uint16_t)CONFIRM_MAGIC) return SS_ERR_READBACK;

    script_store_scan(st);
    return SS_OK;
}

/* ------------------------------------------------------------------- write  */

int script_store_write_pkg(script_store_t *st, const uint8_t *pkg, uint32_t pkg_len,
                           uint32_t seq, int32_t *out_slot) {
    if (st == 0 || pkg == 0 || out_slot == 0) return SS_ERR_PARAM;
    if (s_port == 0) return SS_ERR_PARAM;
    if (pkg_len < (PKG_HDR_SIZE + PKG_HMAC_SIZE) || pkg_len > PKG_MAX_TOTAL) {
        return SS_ERR_PARAM;
    }
    if (pkg_len > (SCRIPT_PAGE_SIZE - FLASH_REC_PKG_OFF)) return SS_ERR_PARAM;
    /* Monotonic sequence: a replayed / older package is refused outright. */
    if (st->max_seq != 0u && seq <= st->max_seq) {
        st->write_fail_cnt++;
        return SS_ERR_SEQ_STALE;
    }
    if (!pkg_header_ok(pkg, pkg_len)) return SS_ERR_VERIFY;
    if (s_verify != 0 && s_verify(pkg, pkg_len) != 0) return SS_ERR_VERIFY;

    const uint32_t crc = script_store_crc32(pkg, pkg_len);
    int32_t slot = script_store_pick_write_slot(st);
    if (slot < 0) {
        st->write_fail_cnt++;
        return SS_ERR_NO_SLOT;
    }
    const uint32_t base = script_store_page_addr(slot);

    /* The caller has already parked the actuators in a safe hold. */
    if (s_port->erase_page(base) != 0) {
        st->write_fail_cnt++;
        return SS_ERR_FLASH_ERASE;
    }

    /* 1) record header without commit_word (offsets 4..15 only). */
    uint8_t hdr[FLASH_REC_HDR_SIZE];
    memset(hdr, 0xFF, sizeof(hdr));
    put_le32(hdr + FLASH_REC_SEQ_OFF, seq);
    put_le32(hdr + FLASH_REC_LEN_OFF, pkg_len);
    put_le32(hdr + FLASH_REC_CRC_OFF, crc);
    if (s_port->program_halfwords(base, hdr, FLASH_REC_HDR_SIZE / 2u) != 0) {
        st->write_fail_cnt++;
        return SS_ERR_FLASH_PROG;
    }

    /* 2) package body, halfword granularity, 0xFF padded. */
    uint32_t off = 0;
    while (off < pkg_len) {
        uint32_t n = pkg_len - off;
        if (n > SS_PKG_RW_CHUNK) n = SS_PKG_RW_CHUNK;
        uint8_t buf[SS_PKG_RW_CHUNK + 1u];
        memcpy(buf, pkg + off, n);
        if ((n & 1u) != 0u) {
            buf[n] = 0xFFu;
            n++;
        }
        if (s_port->program_halfwords(base + FLASH_REC_PKG_OFF + off, buf, n / 2u) != 0) {
            st->write_fail_cnt++;
            return SS_ERR_FLASH_PROG;
        }
        off += n;
    }

    /* 3) readback: header fields and whole package CRC must match. */
    {
        uint8_t rb_hdr[FLASH_REC_HDR_SIZE];
        if (s_port->read(base, rb_hdr, sizeof(rb_hdr)) != 0) {
            st->write_fail_cnt++;
            return SS_ERR_FLASH_READ;
        }
        if (get_le32(rb_hdr + FLASH_REC_SEQ_OFF) != seq ||
            get_le32(rb_hdr + FLASH_REC_LEN_OFF) != pkg_len ||
            get_le32(rb_hdr + FLASH_REC_CRC_OFF) != crc) {
            st->write_fail_cnt++;
            return SS_ERR_READBACK;
        }
        uint32_t rbc = crc32_begin();
        uint32_t pos = 0;
        while (pos < pkg_len) {
            uint8_t buf[SS_PKG_RW_CHUNK];
            uint32_t n = pkg_len - pos;
            if (n > SS_PKG_RW_CHUNK) n = SS_PKG_RW_CHUNK;
            if (s_port->read(base + FLASH_REC_PKG_OFF + pos, buf, n) != 0) {
                st->write_fail_cnt++;
                return SS_ERR_FLASH_READ;
            }
            rbc = crc32_update(rbc, buf, n);
            pos += n;
        }
        if (crc32_end(rbc) != crc) {
            st->write_fail_cnt++;
            return SS_ERR_READBACK;
        }
    }

    /* 4) commit_word LAST - this is the single atomic "record valid" bit. */
    {
        uint8_t cw[2];
        put_le16(cw, (uint16_t)COMMIT_MAGIC);
        if (s_port->program_halfwords(base + FLASH_REC_COMMIT_OFF, cw, 1) != 0) {
            st->write_fail_cnt++;
            return SS_ERR_FLASH_PROG;
        }
        uint8_t rb[2];
        if (s_port->read(base + FLASH_REC_COMMIT_OFF, rb, sizeof(rb)) != 0) {
            st->write_fail_cnt++;
            return SS_ERR_FLASH_READ;
        }
        if (get_le16(rb) != (uint16_t)COMMIT_MAGIC) {
            st->write_fail_cnt++;
            return SS_ERR_READBACK;
        }
    }

    *out_slot = slot;
    return script_store_scan(st); /* refresh metadata, keep RAM activation */
}
