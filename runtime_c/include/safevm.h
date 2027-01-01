/* SafeVM public API — FROZEN CONTRACT. Implement in safevm.c and validator.c.
 * Pure C99, no malloc, no hardware dependencies, int32 arithmetic only.
 */
#ifndef SAFEVM_H
#define SAFEVM_H

#include <stddef.h>
#include <stdint.h>
#include "safevm_abi.h"

#ifdef __cplusplus
extern "C" {
#endif

/*
 * Context holds POINTERS to bytecode body segments (caller guarantees lifetime).
 * Static RAM footprint target: sizeof(SvmContext) <= 256 bytes.
 *
 * body layout: [u16_le init_len][init_bytes][main_bytes]
 *   init segment = body[2 : 2+init_len] (executed once on safevm_init_vars, linear only)
 *   main segment = body[2+init_len : body_len] (executed per tick; pc offsets relative to main start)
 */
typedef struct {
    const uint8_t *init_code;
    const uint8_t *main_code;
    uint16_t init_len;
    uint16_t main_len;
    int32_t vars[MAX_LOCAL_VARS];
    int32_t stack[MAX_STACK_DEPTH];
    uint16_t sp;
    uint16_t pc;
    uint16_t max_steps;
    uint8_t stopped;
    uint8_t allow_backward;
    uint8_t skip_caps;          /* raw fuzz ablation switch: 1 skips permission bitmap checks (never index bounds) */
    uint8_t initialized;
    uint32_t wake_ms;           /* 0 = ready to run; nonzero = resume at pc when now_ms >= wake_ms */
    uint32_t caps_read;
    uint32_t caps_write;
    uint32_t last_steps;
    uint32_t total_steps;
} SvmContext;

SVM_STATIC_ASSERT(sizeof(SvmContext) <= 256, svm_context_size_le_256);

/* ---------------------------------------------------------------------------
 * Extended observation registers (LD_IN fid 6..15)
 *
 * fid 0..5 keep the frozen InputImage semantics.  fid 6..15 are read-only
 * host observations that do NOT enlarge the 32-byte InputImage; they live in
 * the global `svm_ext_inputs[]` array below and are refreshed by whoever owns
 * the input side:
 *   - PC host:    runtime_c/host/safevm_ctypes.py (run_trace) calls
 *                 svm_set_ext_input() before every frame;
 *   - STM32 node: stm32/app/tasks_sensor.c feeds the real MPU6050 axes.
 *
 * spec/abi_spec.py is the single source of truth for these ids, but the
 * generated safevm_abi.h does not export them yet, so they are mirrored here
 * behind #ifndef guards (a future generated header wins without clashing).
 * ------------------------------------------------------------------------- */
#ifndef IN_EXT_ACC_X
#define IN_EXT_ACC_X 6u
#endif
#ifndef IN_EXT_ACC_Y
#define IN_EXT_ACC_Y 7u
#endif
#ifndef IN_EXT_ACC_Z
#define IN_EXT_ACC_Z 8u
#endif
#ifndef IN_EXT_GYRO_X
#define IN_EXT_GYRO_X 9u
#endif
#ifndef IN_EXT_GYRO_Y
#define IN_EXT_GYRO_Y 10u
#endif
#ifndef IN_EXT_GYRO_ABS
#define IN_EXT_GYRO_ABS 11u
#endif
#ifndef IN_EXT_LIN_ACC
#define IN_EXT_LIN_ACC 12u
#endif
#ifndef IN_EXT_DT_MS
#define IN_EXT_DT_MS 13u
#endif
#ifndef IN_EXT_ACC_ABS
#define IN_EXT_ACC_ABS 14u
#endif
#ifndef IN_EXT_RESERVED_15
#define IN_EXT_RESERVED_15 15u
#endif

/* Read-only extended input registers (zero initialised in .bss).  Writers are
 * the platform input owner; readers are OP_LD_IN in safevm.c only.  Writes are
 * single 32-bit stores, so readers on Cortex-M3 see a consistent value. */
extern int32_t svm_ext_inputs[IN_FIELD_COUNT];

/* Thread/ISR-safe-by-size setter: fid >= IN_FIELD_COUNT is ignored (out-of-range
 * ids can only be produced by a corrupt/hostile frame and must never fault). */
void svm_set_ext_input(uint32_t fid, int32_t val);

/* LD_IN fid -> host input capability bit index (see spec/abi_spec.py
 * IN_CAP_BASE_FID).  fid 0..5 map to themselves; the extended fids reuse the
 * existing InputImage capability bits (acc=2, gyro=3, tick/uptime=5, pitch=0).
 * Out-of-range fids are rejected by the bounds check *before* this helper is
 * called.  Kept in the header so validator.c and safevm.c can never drift. */
static inline uint32_t svm_in_cap_base(uint32_t fid)
{
    switch (fid) {
    case 0u:
        return 0u;
    case 1u:
        return 1u;
    case 2u:
    case IN_EXT_ACC_X:
    case IN_EXT_ACC_Y:
    case IN_EXT_ACC_Z:
    case IN_EXT_LIN_ACC:
    case IN_EXT_ACC_ABS:
        return 2u;
    case 3u:
    case IN_EXT_GYRO_X:
    case IN_EXT_GYRO_Y:
    case IN_EXT_GYRO_ABS:
        return 3u;
    case 4u:
        return 4u;
    case 5u:
    case IN_EXT_DT_MS:
        return 5u;
    default:
        return 0u; /* fid 15 (reserved) reuses the pitch capability bit */
    }
}

/* Varint codec (unsigned LEB128 and signed zigzag int32, max 5 bytes for 32-bit). */
size_t svm_encode_uvarint(uint32_t v, uint8_t *out, size_t cap);
size_t svm_encode_svarint(int32_t v, uint8_t *out, size_t cap);
int svm_decode_uvarint(const uint8_t *buf, size_t len, size_t *pos, uint32_t *out); /* 0 ok, -1 fail */
int svm_decode_svarint(const uint8_t *buf, size_t len, size_t *pos, int32_t *out);  /* 0 ok, -1 fail */

/* Configure VM context pointers and limits from an already-validated body.
 * Returns SVM_RET_OK (0) on success, SVM_ERR_CORRUPT_BODY on bad body header. */
int safevm_load(SvmContext *vm, const uint8_t *body, size_t body_len,
                uint16_t max_steps_per_tick, uint8_t allow_backward,
                uint8_t skip_caps, uint32_t caps_read, uint32_t caps_write);

/* Clear runtime execution state (vars/pc/sp/wake_ms/stopped) while keeping config & pointers. */
void safevm_reset_state(SvmContext *vm);

/* Static validator for bytecode body.
 * - Validates init segment (linear arithmetic/var ops only, no jumps/YIELD/LD_IN/LD_FLAG/WR/EMIT/STOP,
 *   stack height 0 at end, no underflow/overflow).
 * - Validates main segment (all opcodes subject to operand bounds & capability bitmasks unless skip_caps,
 *   exact instruction-boundary jump targets, target in [pc_next, main_len], backward jumps only if allow_backward,
 *   CFG stack height consistency via topological worklist over DAG, stack height in [0,16],
 *   stack height must be 0 at YIELD and at HALT/STOP/fall-off, exact max path execution step count per
 *   non-suspended segment <= max_steps_per_tick).
 * - Checks body_len <= PKG_MAX_BODY, init_len + 2 <= body_len, main_len >= 1.
 * - If granted_read/granted_write nonzero semantics: caller checks external ceiling separately;
 *   here code caps must be subset of (caps_read, caps_write) unless skip_caps.
 * Returns SVM_VAL_OK (0) or SVM_VAL_* error code. */
int safevm_validate_body(const uint8_t *body, size_t body_len,
                         uint16_t max_steps_per_tick, uint8_t allow_backward,
                         uint8_t skip_caps, uint32_t caps_read, uint32_t caps_write);

/* Validate 64-byte PkgHeader fields and body consistency (period_code<=5, max_steps in 1..2000,
 * body_len<=768 and matches body_len, target_node in {1,2}, format_ver/abi_version match).
 * Also validates body via safevm_validate_body and external granted ceilings (if nonzero). */
int safevm_validate_pkg_fields(const PkgHeader *hdr, const uint8_t *body,
                               uint32_t granted_caps_read, uint32_t granted_caps_write);

/* Run init segment once to initialize vars[0..7] (linear, budget-limited). */
int safevm_init_vars(SvmContext *vm, uint32_t now_ms);

/* Execute one tick from main bytecode (or resume after YIELD when now_ms >= wake_ms).
 * 'out' is caller-provided candidate buffer pre-initialized with previous approved output.
 * Returns:
 *   SVM_RET_OK (0)       - main finished (or HALT), pc reset to 0 for next tick, out updated
 *   SVM_RET_YIELDED (1)  - suspended at YIELD, wake_ms set, pc points after YIELD
 *   SVM_RET_WAITING (2)  - still waiting (now_ms < wake_ms), nothing executed, out untouched
 *   SVM_RET_DONE (3)     - stopped (STOP instruction reached previously or just executed), out updated/held
 *   >= 100 (SVM_ERR_*)   - runtime fault (step budget / div zero / stack / cap / bad pc / opcode)
 */
int safevm_run_tick(SvmContext *vm, const InputImage *in, OutputImage *out, uint32_t now_ms);

/* Safety Kernel state (owned by host, never by VM). */
typedef struct {
    int32_t last_servo1_cdeg;
    int32_t last_servo2_cdeg;
    uint32_t last_event_ms;
    uint32_t tilt_warn_cdeg;      /* effective parameter (init default e.g. 2000 = 20 deg) */
    uint32_t reject_events;       /* count of ticks where kernel modified script candidate output */
    uint32_t override_active;     /* 1 when interlock (estop/stale) currently forcing safe state */
    /* Goal-tracking slew interpolation for YIELD/sleeping scripts (internal host RAM only,
     * does NOT change any on-wire ABI). When use_vm_wr_mask==0 (default) behaviour is 100%
     * identical to legacy clamp-to-candidate every tick. */
    int32_t target_s1_cdeg;
    int32_t target_s2_cdeg;
    uint32_t use_vm_wr_mask;      /* 1 while applying safety for a VM script tick */
} SafetyState;

/* Per-tick bitmask of WR channels written by the VM in the current tick (cap 0 -> bit 0). */
extern uint32_t svm_vm_tick_wr_mask;

void safety_init_state(SafetyState *st);

/* Apply hard safety rules in-place to candidate 'out' (see spec/slir_and_vm_spec.md section 6).
 * Writes flag 'safety_modified' (0/1) whether kernel modified 'out' relative to input candidate. */
void safety_apply(const InputImage *in, OutputImage *out, uint32_t now_ms,
                  uint32_t period_ms, SafetyState *st, uint8_t *safety_modified);

#ifdef __cplusplus
}
#endif
#endif /* SAFEVM_H */
