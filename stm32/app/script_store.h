/* 4-page rotating script store: planner + transaction logic.
 *
 * Layout of one 1 KiB script page (little endian, offsets from spec/abi_spec.py):
 *   0x00 u16 commit_word   : 0xFFFF erased, 0xC0DE when the record is complete
 *   0x02 u16 confirm_word  : 0xFFFF makes the record a "trial"; 0xC0F1 confirms
 *   0x04 u32 seq           : monotonic_seq of the signed package
 *   0x08 u32 pkg_len       : total package bytes (96..864)
 *   0x0C u32 pkg_crc32     : IEEE CRC32 of the package bytes
 *   0x10 ..                : package bytes (64 B header + body + 32 B HMAC)
 *
 * Crash safety invariants (verified exhaustively by tests_host/):
 *   - commit_word is programmed last, so a torn write never looks committed.
 *   - the active page and the last confirmed page are never erased.
 *   - boot activation only ever picks commit+confirm+HWAC-valid pages, so a
 *     power cut during a trial run naturally falls back to the previous
 *     confirmed version.
 *
 * This file has no hardware dependency and compiles unchanged for the MinGW
 * host test binary (see tests_host/run_host_tests.py).
 */
#ifndef SCRIPT_STORE_H
#define SCRIPT_STORE_H

#include <stdint.h>

#include "flash_port.h"
#include "safevm_compat.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    SS_OK = 0,
    SS_ERR_PARAM = 1,
    SS_ERR_NO_SLOT = 2,
    SS_ERR_VERIFY = 3,
    SS_ERR_FLASH_READ = 4,
    SS_ERR_FLASH_ERASE = 5,
    SS_ERR_FLASH_PROG = 6,
    SS_ERR_READBACK = 7,
    SS_ERR_NO_ENTRY = 8,
    SS_ERR_SEQ_STALE = 9 /* seq is not strictly greater than the stored max_seq */
} script_store_err_t;

typedef struct {
    uint8_t commit_ok;  /* commit magic + len/crc/header/HMAC all valid       */
    uint8_t confirm_ok; /* commit_ok && confirm_word == 0xC0F1                */
    uint8_t virgin;     /* whole page reads 0xFF                              */
    uint8_t reserved;
    uint16_t commit_word;
    uint16_t confirm_word;
    uint32_t seq;
    uint32_t pkg_len;
    uint32_t pkg_crc32;
} script_slot_t;

typedef struct {
    script_slot_t slot[SCRIPT_NUM_PAGES];
    uint32_t max_seq;        /* max seq across commit_ok slots                */
    uint32_t active_seq;     /* RAM activation state (led by the firmware)    */
    int32_t active_slot;     /* slot of active_seq, -1 = builtin safe default */
    int32_t last_good_slot;  /* highest-seq confirm_ok slot, -1 = none        */
    uint32_t last_good_seq;
    uint32_t rollback_cnt;
    uint32_t write_fail_cnt;
} script_store_t;

/* Optional integrity callback: verify HMAC + full package/header validity.
 * Firmware installs one backed by crypto_mini + safevm_validate_pkg_fields.
 * When NULL only the structural header checks are performed (host unit tests). */
typedef int (*script_store_verify_fn)(const uint8_t *pkg, uint32_t pkg_len);

void script_store_set_verify(script_store_verify_fn fn);
script_store_verify_fn script_store_get_verify(void);

/* CRC32/IEEE (identical to zlib.crc32 and crypto_mini crc32_ieee). Kept local
 * so this translation unit has zero firmware dependencies. */
uint32_t script_store_crc32(const uint8_t *data, uint32_t len);

uint32_t script_store_page_addr(int32_t slot);

/* Full scan of the 4 script pages (RAM metadata only; flash is untouched). */
int script_store_scan(script_store_t *st);

/* scan + derive active/last_good bookkeeping, active_slot = -1 (builtin). */
int script_store_init(script_store_t *st);

/* Slot index holding a committed record with this seq, or -1. */
int32_t script_store_find_seq(const script_store_t *st, uint32_t seq);

/* Highest-seq commit_ok slot / highest-seq confirm_ok slot, -1 when none. */
int32_t script_store_best_committed(const script_store_t *st);
int32_t script_store_best_confirmed(const script_store_t *st);

/* Choose where the next package may be written: a virgin page is preferred,
 * otherwise the non-protected page with the lowest seq. -1 = refuse
 * (never erases the active or the last confirmed page). */
int32_t script_store_pick_write_slot(const script_store_t *st);

/* Read-only XIP pointer to the package bytes of a slot (NULL if unmapped). */
const uint8_t *script_store_pkg_ptr(const script_store_t *st, int32_t slot);

/* Program confirm_word = 0xC0F1 on a committed but still virgin halfword.
 * Idempotent: returns SS_OK when already confirmed. */
int script_store_confirm(script_store_t *st, uint32_t seq);

/* Full atomic package install transaction:
 *   erase target page -> write header seq/len/crc -> write package body ->
 *   read back + CRC verify -> program commit_word LAST -> rescan.
 * A power cut at any point leaves the page uncommitted (invisible) or, when it
 * happens after commit_word, fully valid. Returns SS_OK and *out_slot. */
int script_store_write_pkg(script_store_t *st, const uint8_t *pkg, uint32_t pkg_len,
                           uint32_t seq, int32_t *out_slot);

#ifdef __cplusplus
}
#endif
#endif /* SCRIPT_STORE_H */
