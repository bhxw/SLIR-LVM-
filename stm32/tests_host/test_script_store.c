/* Host unit tests for the script store: rotation, crash safety, replay guard.
 * Built and executed by tests_host/run_host_tests.py with MinGW gcc.
 */
#include <stdio.h>
#include <string.h>

#include "flash_port.h"
#include "mock_flash.h"
#include "safevm_abi.h"
#include "script_store.h"

static int g_pass;
static int g_fail;

#define CHECK(cond, ...)                                   \
    do {                                                   \
        if (cond) {                                        \
            g_pass++;                                      \
        } else {                                           \
            g_fail++;                                      \
            printf("FAIL %s:%d: ", __FILE__, __LINE__);    \
            printf(__VA_ARGS__);                           \
            printf("\n");                                  \
        }                                                  \
    } while (0)

/* ------------------------------------------------------------ package builder */

static uint32_t build_pkg(uint8_t *out, uint32_t seq, uint32_t body_len, uint8_t tag) {
    PkgHeader h;
    memset(&h, 0, sizeof(h));
    h.magic[0] = PKG_MAGIC_BYTE0;
    h.magic[1] = PKG_MAGIC_BYTE1;
    h.format_ver = PKG_FORMAT_VERSION;
    h.monotonic_seq = seq;
    h.parent_seq = (seq > 1u) ? seq - 1u : 0u;
    h.abi_version = (uint16_t)ABI_VERSION;
    h.target_node = (uint8_t)NODE_A_PKG;
    h.period_code = 1u;
    h.body_len = (uint16_t)body_len;
    h.max_steps_per_tick = (uint16_t)MAX_STEPS_PER_TICK_DEFAULT;
    h.template_id = 0u;
    if (body_len > PKG_MAX_BODY) body_len = PKG_MAX_BODY;

    for (uint32_t i = 0; i < body_len; i++) out[PKG_HDR_SIZE + i] = (uint8_t)(tag + i * 7u);
    h.body_crc32 = script_store_crc32(out + PKG_HDR_SIZE, body_len);
    memcpy(out, &h, sizeof(h));
    memset(out + PKG_HDR_SIZE + body_len, 0xAA, PKG_HMAC_SIZE);
    return PKG_HDR_SIZE + body_len + PKG_HMAC_SIZE;
}

/* Mock integrity callback: the "HMAC" is 32 x 0xAA. */
static int test_verify(const uint8_t *pkg, uint32_t pkg_len) {
    if (pkg_len < PKG_HDR_SIZE + PKG_HMAC_SIZE) return -1;
    for (uint32_t i = pkg_len - PKG_HMAC_SIZE; i < pkg_len; i++) {
        if (pkg[i] != 0xAAu) return -1;
    }
    return 0;
}

/* Write (and optionally confirm) one version. Returns the slot or -1. */
static int32_t install_version(script_store_t *st, uint32_t seq, uint32_t body_len,
                               int confirm) {
    uint8_t pkg[PKG_MAX_TOTAL];
    uint32_t len = build_pkg(pkg, seq, body_len, (uint8_t)seq);
    int32_t slot = -1;
    int rc = script_store_write_pkg(st, pkg, len, seq, &slot);
    if (rc != SS_OK) {
        printf("FAIL: write seq=%lu rc=%d\n", (unsigned long)seq, rc);
        g_fail++;
        return -1;
    }
    st->active_slot = slot;
    st->active_seq = seq;
    if (confirm) {
        rc = script_store_confirm(st, seq);
        if (rc != SS_OK) {
            printf("FAIL: confirm seq=%lu rc=%d\n", (unsigned long)seq, rc);
            g_fail++;
            return -1;
        }
    }
    return slot;
}

static int page_contains(uint32_t page_addr, uint32_t addr) {
    return addr >= page_addr && addr < page_addr + SCRIPT_PAGE_SIZE;
}

/* --------------------------------------------------------- test 1: rotation */

static void test_rotation_12_versions(void) {
    script_store_t st;
    mock_flash_reset();
    CHECK(flash_port_bind(mock_flash_port()) == 0, "bind failed");
    script_store_set_verify(test_verify);
    CHECK(script_store_init(&st) == 0, "init failed");
    CHECK(st.max_seq == 0u, "fresh flash max_seq=%lu", (unsigned long)st.max_seq);
    CHECK(st.last_good_slot == -1, "fresh flash has last_good");

    uint32_t prev_max = 0;
    uint32_t total_erases = 0;
    for (uint32_t seq = 1; seq <= 12; seq++) {
        int32_t prot_a = st.active_slot;
        int32_t prot_g = st.last_good_slot;
        mock_flash_stats_reset();

        int32_t slot = install_version(&st, seq, 200u + (seq * 8u), (seq % 3u) == 0u);
        CHECK(slot >= 0, "seq %lu not written", (unsigned long)seq);
        total_erases += mock_flash_erase_count();

        /* The active and last-good pages must never be erased. */
        for (uint32_t i = 0; i < mock_flash_erase_log_len(); i++) {
            uint32_t a = mock_flash_erase_log_at(i);
            if (prot_a >= 0) {
                CHECK(!page_contains(script_store_page_addr(prot_a), a),
                      "seq %lu erased ACTIVE page %ld", (unsigned long)seq,
                      (long)prot_a);
            }
            if (prot_g >= 0) {
                CHECK(!page_contains(script_store_page_addr(prot_g), a),
                      "seq %lu erased LAST_GOOD page %ld", (unsigned long)seq,
                      (long)prot_g);
            }
        }
        CHECK(mock_flash_pgerr_count() == 0u, "seq %lu caused %lu PGERR",
              (unsigned long)seq, (unsigned long)mock_flash_pgerr_count());

        CHECK(st.max_seq == seq, "max_seq=%lu expected %lu",
              (unsigned long)st.max_seq, (unsigned long)seq);
        CHECK(st.max_seq >= prev_max, "max_seq regressed at seq %lu",
              (unsigned long)seq);
        prev_max = st.max_seq;

        /* Package must still be readable and CRC-consistent. */
        const uint8_t *p = script_store_pkg_ptr(&st, slot);
        CHECK(p != 0, "pkg_ptr NULL for seq %lu", (unsigned long)seq);
        if (p != 0) {
            CHECK(script_store_crc32(p, st.slot[slot].pkg_len) == st.slot[slot].pkg_crc32,
                  "CRC mismatch after write seq %lu", (unsigned long)seq);
        }
        CHECK(st.slot[slot].commit_ok == 1u, "slot not committed seq %lu",
              (unsigned long)seq);

        /* Only four pages exist: rotation must have recycled some of them. */
        if (seq == 12u) {
            CHECK(total_erases >= 8u, "too few erases: %lu",
                  (unsigned long)total_erases);
            CHECK(st.last_good_seq == 12u, "last_good_seq=%lu",
                  (unsigned long)st.last_good_seq);
        }
    }
    script_store_set_verify(0);
}

/* ------------------------------------------------- test 2: power-loss matrix */

typedef struct {
    uint32_t confirmed_seq; /* highest version confirmed before the cut */
    uint32_t next_seq;      /* version being installed when power is cut  */
    uint32_t body_len;
} base_case_t;

static void build_base(const base_case_t *bc, script_store_t *st) {
    mock_flash_reset();
    flash_port_bind(mock_flash_port());
    script_store_set_verify(test_verify);
    script_store_init(st);
    for (uint32_t seq = 1; seq <= bc->confirmed_seq; seq++) {
        int confirm = (seq % 2u) == 0u ? 1 : 1; /* every version confirmed here */
        install_version(st, seq, 120u, confirm);
    }
}

static void test_power_loss_matrix(void) {
    /* Cut during the install of a new version on top of three base layouts. */
    base_case_t cases[4];
    cases[0].confirmed_seq = 2u;
    cases[0].next_seq = 3u;
    cases[0].body_len = 200u;
    cases[1].confirmed_seq = 3u;
    cases[1].next_seq = 4u;
    cases[1].body_len = 400u;
    cases[2].confirmed_seq = 4u; /* all four pages used, rotation required */
    cases[2].next_seq = 5u;
    cases[2].body_len = 768u;
    cases[3].confirmed_seq = 5u;
    cases[3].next_seq = 6u;
    cases[3].body_len = 96u;

    uint32_t cut_points_tested = 0;

    for (unsigned c = 0; c < sizeof(cases) / sizeof(cases[0]); c++) {
        const base_case_t *bc = &cases[c];
        /* How many flash operations does one full install need? */
        uint8_t pkg[PKG_MAX_TOTAL];
        uint32_t pkg_len = build_pkg(pkg, bc->next_seq, bc->body_len, 0x5Au);
        uint32_t total_ops = 1u + (FLASH_REC_HDR_SIZE / 2u) + (pkg_len / 2u) + 1u;

        for (uint32_t cut = 1; cut <= total_ops; cut++) {
            script_store_t st;
            build_base(bc, &st);
            uint32_t base_max = st.max_seq;
            uint32_t base_good = st.last_good_seq;
            CHECK(base_good == bc->confirmed_seq, "base last_good=%lu expected %lu",
                  (unsigned long)base_good, (unsigned long)bc->confirmed_seq);

            mock_flash_power_cut_after(cut);
            int32_t slot = -1;
            int rc = script_store_write_pkg(&st, pkg, pkg_len, bc->next_seq, &slot);
            int completed = (rc == SS_OK) ? 1 : 0;
            mock_flash_power_restore();

            /* ---- "reboot": RAM metadata lost, flash content preserved ---- */
            script_store_t rb;
            CHECK(script_store_init(&rb) == 0, "reboot scan failed");
            cut_points_tested++;

            CHECK(rb.last_good_seq == base_good,
                  "case %u cut %lu: last_good=%lu expected %lu", c, (unsigned long)cut,
                  (unsigned long)rb.last_good_seq, (unsigned long)base_good);
            CHECK(rb.last_good_slot >= 0, "case %u cut %lu: lost confirmed page", c,
                  (unsigned long)cut);
            if (rb.last_good_slot >= 0) {
                CHECK(rb.slot[rb.last_good_slot].confirm_ok == 1u,
                      "case %u cut %lu: confirmed flag lost", c, (unsigned long)cut);
                CHECK(rb.slot[rb.last_good_slot].seq == base_good,
                      "case %u cut %lu: confirmed slot seq mismatch", c,
                      (unsigned long)cut);
            }
            CHECK(rb.max_seq >= base_max,
                  "case %u cut %lu: max_seq regressed %lu < %lu", c,
                  (unsigned long)cut, (unsigned long)rb.max_seq,
                  (unsigned long)base_max);
            if (completed) {
                CHECK(rb.max_seq == bc->next_seq,
                      "case %u cut %lu: completed write not visible", c,
                      (unsigned long)cut);
            } else {
                CHECK(rb.max_seq == base_max || rb.max_seq == bc->next_seq,
                      "case %u cut %lu: unexpected max_seq %lu", c, (unsigned long)cut,
                      (unsigned long)rb.max_seq);
            }
            /* A torn record must never be reported as committed data. */
            if (!completed) {
                int32_t partial = script_store_find_seq(&rb, bc->next_seq);
                if (partial >= 0) {
                    CHECK(rb.slot[partial].commit_ok == 0u,
                          "case %u cut %lu: torn record looks valid", c,
                          (unsigned long)cut);
                }
            }
        }
    }
    printf("  power-loss matrix: %lu cut points exercised\n",
           (unsigned long)cut_points_tested);
    script_store_set_verify(0);
}

/* ------------------------------------------- test 3: confirm survives reboot */

static void test_confirm_and_reboot(void) {
    script_store_t st;
    mock_flash_reset();
    flash_port_bind(mock_flash_port());
    script_store_set_verify(test_verify);
    script_store_init(&st);

    install_version(&st, 1u, 200u, 1);
    install_version(&st, 2u, 200u, 1);
    /* version 3 uploaded + activated as a trial, power is cut before confirm */
    int32_t trial = install_version(&st, 3u, 200u, 0);
    CHECK(trial >= 0, "trial install failed");
    CHECK(st.last_good_seq == 2u, "last_good=%lu", (unsigned long)st.last_good_seq);

    script_store_t rb;
    script_store_init(&rb); /* reboot: trial must NOT become active version */
    int32_t active = script_store_best_confirmed(&rb);
    CHECK(active >= 0, "no confirmed slot after reboot");
    CHECK(rb.slot[active].seq == 2u, "reboot picked seq %lu instead of 2",
          (unsigned long)rb.slot[active].seq);

    /* Now confirm version 3 and reboot again: it must become the active one. */
    CHECK(script_store_confirm(&st, 3u) == SS_OK, "confirm seq 3 failed");
    script_store_init(&rb);
    active = script_store_best_confirmed(&rb);
    CHECK(active >= 0, "no confirmed slot after second reboot");
    CHECK(rb.slot[active].seq == 3u, "after confirm reboot picked seq %lu instead of 3",
          (unsigned long)rb.slot[active].seq);
    CHECK(rb.max_seq == 3u, "max_seq=%lu", (unsigned long)rb.max_seq);

    /* Confirm is idempotent and must not touch an already programmed halfword. */
    CHECK(script_store_confirm(&st, 3u) == SS_OK, "idempotent confirm failed");
    CHECK(mock_flash_pgerr_count() == 0u, "confirm produced PGERR");
    script_store_set_verify(0);
}

/* ---------------------------------------------------- test 4: replay guard */

static void test_replay_guard(void) {
    script_store_t st;
    mock_flash_reset();
    flash_port_bind(mock_flash_port());
    script_store_set_verify(test_verify);
    script_store_init(&st);
    for (uint32_t seq = 1; seq <= 5; seq++) install_version(&st, seq, 200u, 1);
    CHECK(st.max_seq == 5u, "max_seq=%lu", (unsigned long)st.max_seq);

    uint8_t pkg[PKG_MAX_TOTAL];
    uint32_t len = build_pkg(pkg, 5u, 200u, 1);
    int32_t slot = -1;
    CHECK(script_store_write_pkg(&st, pkg, len, 5u, &slot) == SS_ERR_SEQ_STALE,
          "replayed seq 5 accepted");
    len = build_pkg(pkg, 4u, 200u, 1);
    CHECK(script_store_write_pkg(&st, pkg, len, 4u, &slot) == SS_ERR_SEQ_STALE,
          "replayed seq 4 accepted");
    len = build_pkg(pkg, 6u, 200u, 1);
    CHECK(script_store_write_pkg(&st, pkg, len, 6u, &slot) == SS_OK,
          "new seq 6 rejected");
    CHECK(st.max_seq == 6u, "max_seq=%lu after seq 6", (unsigned long)st.max_seq);
    script_store_set_verify(0);
}

/* -------------------------------------- test 5: reject bad CRC/HMAC/header */

static void test_reject_corrupt_packages(void) {
    script_store_t st;
    uint8_t pkg[PKG_MAX_TOTAL];
    mock_flash_reset();
    flash_port_bind(mock_flash_port());
    script_store_set_verify(test_verify);
    script_store_init(&st);

    uint32_t len = build_pkg(pkg, 1u, 200u, 7u);
    pkg[PKG_HDR_SIZE + 5u] ^= 0xFFu; /* break body -> header CRC mismatch */
    int32_t slot = -1;
    CHECK(script_store_write_pkg(&st, pkg, len, 1u, &slot) == SS_ERR_VERIFY,
          "corrupt body accepted");

    len = build_pkg(pkg, 2u, 200u, 7u);
    pkg[len - 1u] = 0x00u; /* break mock HMAC */
    CHECK(script_store_write_pkg(&st, pkg, len, 2u, &slot) == SS_ERR_VERIFY,
          "bad HMAC accepted");

    len = build_pkg(pkg, 3u, 200u, 7u);
    pkg[0] = 0x00u; /* break magic */
    CHECK(script_store_write_pkg(&st, pkg, len, 3u, &slot) == SS_ERR_VERIFY,
          "bad magic accepted");
    CHECK(st.max_seq == 0u, "corrupt package changed max_seq");

    /* A page whose commit_word is present but whose body was corrupted later
     * (bit rot) must be ignored by the scan. */
    len = build_pkg(pkg, 4u, 200u, 9u);
    CHECK(script_store_write_pkg(&st, pkg, len, 4u, &slot) == SS_OK, "valid write");
    uint8_t *flash = mock_flash_bytes();
    uint32_t off = (SCRIPT_PAGE_ADDR_0 - MOCK_FLASH_BASE) +
                   (uint32_t)slot * SCRIPT_PAGE_SIZE + FLASH_REC_PKG_OFF + 100u;
    flash[off] ^= 0x01u;
    script_store_t rb;
    script_store_init(&rb);
    CHECK(rb.slot[slot].commit_ok == 0u, "bit-rotten page still considered valid");
    CHECK(rb.max_seq == 0u, "bit-rotten page raised max_seq");
    script_store_set_verify(0);
}

/* ------------------------------------------------- test 6: planner invariants */

static void test_planner_invariants(void) {
    script_store_t st;
    mock_flash_reset();
    flash_port_bind(mock_flash_port());
    script_store_set_verify(test_verify);
    script_store_init(&st);

    /* Fresh store: first virgin page wins. */
    CHECK(script_store_pick_write_slot(&st) == 0, "fresh pick=%ld",
          (long)script_store_pick_write_slot(&st));

    install_version(&st, 1u, 120u, 1); /* slot 0, confirmed   */
    install_version(&st, 2u, 120u, 1); /* slot 1, confirmed -> last_good */
    install_version(&st, 3u, 120u, 0); /* slot 2 committed trial */
    install_version(&st, 4u, 120u, 0); /* slot 3 committed trial, active */
    CHECK(st.last_good_slot == 1, "last_good=%ld", (long)st.last_good_slot);
    CHECK(st.active_slot == 3, "active=%ld", (long)st.active_slot);
    /* No virgin left; the non-protected page with the lowest seq is slot 0
     * (seq 1). Erasing an *older* confirmed page is allowed: last_good (seq 2)
     * plus the rotation rule keep the fail-safe property. */
    int32_t pick = script_store_pick_write_slot(&st);
    CHECK(pick == 0, "rotation pick=%ld expected 0", (long)pick);
    CHECK(pick != st.active_slot && pick != st.last_good_slot,
          "planner selected a protected page");

    /* All four pages now hold data; the protected ones must still be refused. */
    install_version(&st, 5u, 120u, 0); /* recycles slot 0 */
    CHECK(st.last_good_slot == 1, "last_good moved to %ld", (long)st.last_good_slot);
    int32_t pick2 = script_store_pick_write_slot(&st);
    CHECK(pick2 >= 0 && pick2 != st.active_slot && pick2 != st.last_good_slot,
          "second rotation pick=%ld protected", (long)pick2);
    script_store_set_verify(0);
}

int main(void) {
    printf("script_store host tests (mock 64 KiB flash)\n");
    test_rotation_12_versions();
    test_power_loss_matrix();
    test_confirm_and_reboot();
    test_replay_guard();
    test_reject_corrupt_packages();
    test_planner_invariants();
    printf("TESTS: %d passed, %d failed\n", g_pass, g_fail);
    return (g_fail == 0) ? 0 : 1;
}
