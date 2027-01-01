#include "mock_flash.h"

#include <string.h>

static uint8_t g_flash[MOCK_FLASH_SIZE];

/* Remaining flash operations until the simulated power cut. */
static uint32_t g_ops_left = 0xFFFFFFFFu;
static int g_cut = 0;

static uint32_t g_pgerr;
static uint32_t g_erase_ops;
static uint32_t g_program_ops;

static uint32_t g_erase_log[64];
static uint32_t g_erase_log_len;

static int addr_to_off(uint32_t addr, size_t len, size_t *off) {
    if (addr < MOCK_FLASH_BASE) return -1;
    uint32_t rel = addr - MOCK_FLASH_BASE;
    if ((size_t)rel + len > MOCK_FLASH_SIZE) return -1;
    *off = (size_t)rel;
    return 0;
}

/* Consume one flash operation from the power budget. 0 = no power. */
static int consume_op(void) {
    if (g_ops_left == 0u) {
        g_cut = 1;
        return 0;
    }
    g_ops_left--;
    if (g_ops_left == 0u) g_cut = 1; /* last allowed op completes, then dark */
    return 1;
}

static int mock_read(uint32_t addr, uint8_t *dst, size_t len) {
    size_t off;
    if (dst == 0) return -1;
    if (addr_to_off(addr, len, &off) != 0) return -1;
    memcpy(dst, &g_flash[off], len);
    return 0; /* reads always work: flash is non-volatile */
}

static int mock_erase_page(uint32_t addr) {
    size_t off;
    uint32_t page = (addr - MOCK_FLASH_BASE) / 1024u;
    if (addr_to_off(addr, 1024u, &off) != 0) return -1;
    if (!consume_op()) return -1;
    memset(&g_flash[(size_t)page * 1024u], 0xFF, 1024u);
    g_erase_ops++;
    if (g_erase_log_len < (sizeof(g_erase_log) / sizeof(g_erase_log[0]))) {
        g_erase_log[g_erase_log_len++] = MOCK_FLASH_BASE + page * 1024u;
    }
    return 0;
}

static int mock_program_halfwords(uint32_t addr, const uint8_t *src, size_t halfwords) {
    size_t off;
    if (src == 0) return -1;
    if ((addr & 1u) != 0u) return -1;
    if (addr_to_off(addr, halfwords * 2u, &off) != 0) return -1;
    for (size_t i = 0; i < halfwords; i++) {
        uint16_t cur, want, next;
        if (!consume_op()) return -1; /* power cut in the middle of the write */
        cur = (uint16_t)(g_flash[off + 2 * i] | ((uint16_t)g_flash[off + 2 * i + 1] << 8));
        want = (uint16_t)(src[2 * i] | ((uint16_t)src[2 * i + 1] << 8));
        next = (uint16_t)(cur & want);
        if (next != want) { /* would need a 0 -> 1 transition: PGERR */
            g_pgerr++;
            return -1;
        }
        g_flash[off + 2 * i] = (uint8_t)(next & 0xFFu);
        g_flash[off + 2 * i + 1] = (uint8_t)(next >> 8);
        g_program_ops++;
    }
    return 0;
}

static const uint8_t *mock_map(uint32_t addr) {
    size_t off;
    if (addr_to_off(addr, 0, &off) != 0) return 0;
    return &g_flash[off];
}

static const flash_port_t g_port = {mock_read, mock_erase_page, mock_program_halfwords,
                                    mock_map};

void mock_flash_reset(void) {
    memset(g_flash, 0xFF, sizeof(g_flash));
    g_ops_left = 0xFFFFFFFFu;
    g_cut = 0;
    g_pgerr = 0;
    g_erase_ops = 0;
    g_program_ops = 0;
    g_erase_log_len = 0;
}

const flash_port_t *mock_flash_port(void) { return &g_port; }

void mock_flash_power_cut_after(uint32_t n) {
    g_ops_left = n;
    g_cut = 0;
}

void mock_flash_power_restore(void) {
    g_ops_left = 0xFFFFFFFFu;
    g_cut = 0;
}

int mock_flash_powered(void) { return g_cut ? 0 : 1; }

uint32_t mock_flash_pgerr_count(void) { return g_pgerr; }
uint32_t mock_flash_erase_count(void) { return g_erase_ops; }
uint32_t mock_flash_program_count(void) { return g_program_ops; }

void mock_flash_stats_reset(void) {
    g_pgerr = 0;
    g_erase_ops = 0;
    g_program_ops = 0;
    g_erase_log_len = 0;
}

uint32_t mock_flash_erase_log_len(void) { return g_erase_log_len; }

uint32_t mock_flash_erase_log_at(uint32_t idx) {
    return (idx < g_erase_log_len) ? g_erase_log[idx] : 0u;
}

uint8_t *mock_flash_bytes(void) { return g_flash; }
