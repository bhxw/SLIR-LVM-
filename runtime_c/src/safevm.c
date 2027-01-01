/* SafeVM pure C99 runtime.
 *
 * Implements the execution model frozen in trustlogic/spec/wire_and_semantics.md
 * section 4 (and section 6 of the STM32 side contract):
 *   - LEB128 / zigzag varint codec
 *   - safevm_load / safevm_reset_state / safevm_init_vars / safevm_run_tick
 *
 * Constraints honoured here:
 *   - C99 only, -Wall -Wextra clean, zero malloc/free, zero hardware access.
 *   - No C undefined behaviour: signed add/sub/mul are computed in uint32 and
 *     mapped back (two's complement wrap), INT32_MIN / -1 division and
 *     ABS(INT32_MIN) are special-cased, pointer reads are byte-wise (no
 *     unaligned pointer casts).
 *   - All stack/vars memory accesses are bounds checked even when skip_caps
 *     is used for raw fuzzing (an ablation switch must never become a memory
 *     safety switch).
 */
#include <string.h>

#include "safevm.h"

/* ------------------------------------------------------------------------- */
/* Extended LD_IN observation registers (fid 6..15).                         */
/*                                                                           */
/* Kept OUT of InputImage so the frozen 32-byte physical ABI is untouched.   */
/* The input owner (PC host run_trace / STM32 sensor task) publishes values   */
/* through svm_set_ext_input(); the VM only ever reads.  .bss => zero init.   */
/* ------------------------------------------------------------------------- */
int32_t svm_ext_inputs[IN_FIELD_COUNT];
uint32_t svm_vm_tick_wr_mask = 0u;

void svm_set_ext_input(uint32_t fid, int32_t val)
{
    if (fid < (uint32_t)IN_FIELD_COUNT) {
        svm_ext_inputs[fid] = val;
    }
}

/* ------------------------------------------------------------------------- */
/* Little endian byte helpers (alignment safe; no pointer casts).            */
/* ------------------------------------------------------------------------- */
static uint16_t rd_u16le(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

/* ------------------------------------------------------------------------- */
/* Varint codec                                                              */
/* ------------------------------------------------------------------------- */

size_t svm_encode_uvarint(uint32_t v, uint8_t *out, size_t cap)
{
    size_t n = 0;

    if (out == NULL) {
        return 0;
    }
    do {
        uint8_t b = (uint8_t)(v & 0x7Fu);
        v >>= 7;
        if (v != 0u) {
            b = (uint8_t)(b | 0x80u);
        }
        if (n >= cap) {
            return 0; /* capacity too small: nothing usable written */
        }
        out[n] = b;
        n++;
    } while (v != 0u);
    return n;
}

size_t svm_encode_svarint(int32_t v, uint8_t *out, size_t cap)
{
    /* zigzag with unsigned arithmetic only: no INT32_MIN negation UB. */
    uint32_t u = (uint32_t)v << 1;
    if (v < 0) {
        u = ~u;
    }
    return svm_encode_uvarint(u, out, cap);
}

int svm_decode_uvarint(const uint8_t *buf, size_t len, size_t *pos, uint32_t *out)
{
    size_t p;
    uint32_t v = 0;
    int i;

    if (buf == NULL || pos == NULL || out == NULL) {
        return -1;
    }
    p = *pos;
    for (i = 0; i < 5; i++) {
        uint8_t b;
        if (p >= len) {
            return -1; /* truncated */
        }
        b = buf[p];
        p++;
        if (i == 4) {
            /* 5th byte carries only bits 28..31: 0x0F is the maximum legal
             * value; anything larger is either overflow or a 6th byte. */
            if (b > 0x0Fu) {
                return -1;
            }
            v |= ((uint32_t)b) << 28;
            *pos = p;
            *out = v;
            return 0;
        }
        v |= ((uint32_t)(b & 0x7Fu)) << (7 * i);
        if ((b & 0x80u) == 0u) {
            *pos = p;
            *out = v;
            return 0;
        }
    }
    return -1; /* unreachable: 5th byte either returns or fails above */
}

int svm_decode_svarint(const uint8_t *buf, size_t len, size_t *pos, int32_t *out)
{
    uint32_t zz;
    uint32_t mask;

    if (out == NULL) {
        return -1;
    }
    if (svm_decode_uvarint(buf, len, pos, &zz) != 0) {
        return -1;
    }
    /* zigzag decode: (zz >> 1) ^ -(zz & 1), all in unsigned arithmetic. */
    mask = 0u - (zz & 1u);
    *out = (int32_t)((zz >> 1) ^ mask);
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Shared ALU helpers                                                        */
/* ------------------------------------------------------------------------- */

/* Binary ALU op.  Returns 0 on success, SVM_ERR_DIV_ZERO for /0 and %0.
 * All arithmetic wraps deterministically (uint32 then cast back). */
static int svm_alu_binary(uint8_t op, int32_t a, int32_t b, int32_t *r)
{
    switch (op) {
    case OP_ADD:
        *r = (int32_t)((uint32_t)a + (uint32_t)b);
        return 0;
    case OP_SUB:
        *r = (int32_t)((uint32_t)a - (uint32_t)b);
        return 0;
    case OP_MUL:
        *r = (int32_t)((uint32_t)a * (uint32_t)b);
        return 0;
    case OP_DIV:
        if (b == 0) {
            return SVM_ERR_DIV_ZERO;
        }
        if (a == INT32_MIN && b == -1) {
            *r = INT32_MIN; /* saturate instead of trapping/UB */
        } else {
            *r = a / b; /* C99 truncating division, deterministic */
        }
        return 0;
    case OP_MOD:
        if (b == 0) {
            return SVM_ERR_DIV_ZERO;
        }
        if (a == INT32_MIN && b == -1) {
            *r = 0;
        } else {
            *r = a % b; /* C99 truncating remainder, deterministic */
        }
        return 0;
    case OP_MIN:
        *r = (a < b) ? a : b;
        return 0;
    case OP_MAX:
        *r = (a > b) ? a : b;
        return 0;
    case OP_LT:
        *r = (a < b) ? 1 : 0;
        return 0;
    case OP_GT:
        *r = (a > b) ? 1 : 0;
        return 0;
    case OP_LE:
        *r = (a <= b) ? 1 : 0;
        return 0;
    case OP_GE:
        *r = (a >= b) ? 1 : 0;
        return 0;
    case OP_EQ:
        *r = (a == b) ? 1 : 0;
        return 0;
    case OP_NE:
        *r = (a != b) ? 1 : 0;
        return 0;
    case OP_AND:
        *r = ((a != 0) && (b != 0)) ? 1 : 0;
        return 0;
    case OP_OR:
        *r = ((a != 0) || (b != 0)) ? 1 : 0;
        return 0;
    default:
        return SVM_ERR_BAD_OPCODE;
    }
}

/* Unary ALU op (ABS / NOT).  Returns 0 on success. */
static int svm_alu_unary(uint8_t op, int32_t a, int32_t *r)
{
    switch (op) {
    case OP_ABS:
        if (a == INT32_MIN) {
            *r = INT32_MAX; /* saturating, avoids -INT32_MIN UB */
        } else {
            *r = (a < 0) ? (-a) : a;
        }
        return 0;
    case OP_NOT:
        *r = (a == 0) ? 1 : 0;
        return 0;
    default:
        return SVM_ERR_BAD_OPCODE;
    }
}

/* Compute a jump destination.
 * pc_after = offset of the byte following the jump operand (i.e. next insn).
 * Returns 0 and writes *target, or -1 when out of range / backwards. */
static int svm_jump_target(uint16_t pc_after, int32_t off, uint16_t main_len,
                           uint8_t allow_backward, uint16_t *target)
{
    int64_t t = (int64_t)(int32_t)pc_after + (int64_t)off;

    if (t < 0 || t > (int64_t)main_len) {
        return -1;
    }
    if (allow_backward == 0u && t < (int64_t)pc_after) {
        return -1; /* product mode: only forward edges, verified double-safety */
    }
    *target = (uint16_t)t;
    return 0;
}

/* ------------------------------------------------------------------------- */
/* load / reset                                                              */
/* ------------------------------------------------------------------------- */

int safevm_load(SvmContext *vm, const uint8_t *body, size_t body_len,
                uint16_t max_steps_per_tick, uint8_t allow_backward,
                uint8_t skip_caps, uint32_t caps_read, uint32_t caps_write)
{
    size_t init_len;
    size_t main_len;

    if (vm == NULL || body == NULL) {
        return SVM_ERR_CORRUPT_BODY;
    }
    if (body_len < 3u) {
        return SVM_ERR_CORRUPT_BODY;
    }
    init_len = (size_t)rd_u16le(body);
    if ((size_t)2u + init_len > body_len) {
        return SVM_ERR_CORRUPT_BODY;
    }
    main_len = body_len - (size_t)2u - init_len;
    if (main_len < 1u) {
        return SVM_ERR_CORRUPT_BODY;
    }
    if (main_len > 0xFFFFu) {
        return SVM_ERR_CORRUPT_BODY; /* main_len is uint16 in the context */
    }

    vm->init_code = body + 2;
    vm->main_code = body + 2 + init_len;
    vm->init_len = (uint16_t)init_len;
    vm->main_len = (uint16_t)main_len;
    vm->max_steps = max_steps_per_tick;
    vm->allow_backward = (allow_backward != 0u) ? 1u : 0u;
    vm->skip_caps = (skip_caps != 0u) ? 1u : 0u;
    vm->caps_read = caps_read;
    vm->caps_write = caps_write;
    safevm_reset_state(vm);
    return SVM_RET_OK;
}

void safevm_reset_state(SvmContext *vm)
{
    int i;

    if (vm == NULL) {
        return;
    }
    for (i = 0; i < (int)MAX_LOCAL_VARS; i++) {
        vm->vars[i] = 0;
    }
    for (i = 0; i < (int)MAX_STACK_DEPTH; i++) {
        vm->stack[i] = 0;
    }
    vm->sp = 0u;
    vm->pc = 0u;
    vm->stopped = 0u;
    vm->initialized = 0u;
    vm->wake_ms = 0u;
    vm->last_steps = 0u;
    vm->total_steps = 0u;
    /* init_code / main_code / init_len / main_len / allow_backward /
     * skip_caps / caps_read / caps_write are configuration and stay intact. */
}

/* ------------------------------------------------------------------------- */
/* init segment: run once, linear only (pure value-stack instructions)       */
/* ------------------------------------------------------------------------- */

#define SVM_INIT_FAULT(code_)             \
    do {                                  \
        vm->sp = 0u;                      \
        vm->pc = 0u;                      \
        return (code_);                   \
    } while (0)

#define SVM_INIT_PUSH(v_)                          \
    do {                                           \
        if (sp >= (int32_t)MAX_STACK_DEPTH) {      \
            SVM_INIT_FAULT(SVM_ERR_STACK_OVERFLOW);\
        }                                          \
        stk[sp] = (v_);                            \
        sp++;                                      \
    } while (0)

#define SVM_INIT_POP(dst_)                          \
    do {                                            \
        if (sp < 1) {                               \
            SVM_INIT_FAULT(SVM_ERR_STACK_UNDERFLOW);\
        }                                           \
        sp--;                                       \
        (dst_) = stk[sp];                           \
    } while (0)

#define SVM_INIT_POP2(a_, b_)                        \
    do {                                             \
        if (sp < 2) {                                \
            SVM_INIT_FAULT(SVM_ERR_STACK_UNDERFLOW); \
        }                                            \
        sp--;                                        \
        (b_) = stk[sp];                              \
        sp--;                                        \
        (a_) = stk[sp];                              \
    } while (0)

#define SVM_INIT_POP3(a_, b_, c_)                    \
    do {                                             \
        if (sp < 3) {                                \
            SVM_INIT_FAULT(SVM_ERR_STACK_UNDERFLOW); \
        }                                            \
        sp--;                                        \
        (c_) = stk[sp];                              \
        sp--;                                        \
        (b_) = stk[sp];                              \
        sp--;                                        \
        (a_) = stk[sp];                              \
    } while (0)

#define SVM_INIT_DEC_U(dst_)                                                  \
    do {                                                                      \
        size_t pos_ = (size_t)pc;                                             \
        if (svm_decode_uvarint(code, len, &pos_, &(dst_)) != 0) {             \
            SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);                             \
        }                                                                     \
        pc = (uint16_t)pos_;                                                  \
    } while (0)

#define SVM_INIT_DEC_S(dst_)                                                  \
    do {                                                                      \
        size_t pos_ = (size_t)pc;                                             \
        if (svm_decode_svarint(code, len, &pos_, &(dst_)) != 0) {             \
            SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);                             \
        }                                                                     \
        pc = (uint16_t)pos_;                                                  \
    } while (0)

int safevm_init_vars(SvmContext *vm, uint32_t now_ms)
{
    const uint8_t *code;
    size_t len;
    int32_t *stk;
    uint16_t pc = 0u;
    int32_t sp = 0;
    uint32_t steps = 0;
    (void)now_ms; /* init segment has no time dependency */

    if (vm == NULL) {
        return SVM_ERR_CORRUPT_BODY;
    }
    code = vm->init_code;
    len = (size_t)vm->init_len;
    stk = vm->stack;
    vm->initialized = 0u;
    vm->sp = 0u;
    vm->pc = 0u;
    vm->stopped = 0u;
    vm->wake_ms = 0u;
    vm->last_steps = 0u;

    while ((size_t)pc < len) {
        uint8_t op;
        int32_t a, b, c, r;

        if (pc >= vm->init_len) { /* defensive: uint16 wrap guard */
            break;
        }
        op = code[pc];
        pc++;
        steps++;
        if (steps > (uint32_t)vm->max_steps) {
            SVM_INIT_FAULT(SVM_ERR_STEP_BUDGET);
        }
        switch (op) {
        case OP_NOP:
            break;
        case OP_PUSH:
            SVM_INIT_DEC_S(a);
            SVM_INIT_PUSH(a);
            break;
        case OP_LD: {
            uint32_t slot;
            SVM_INIT_DEC_U(slot);
            if (slot >= MAX_LOCAL_VARS) {
                SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            SVM_INIT_PUSH(vm->vars[slot]);
            break;
        }
        case OP_ST: {
            uint32_t slot;
            SVM_INIT_DEC_U(slot);
            if (slot >= MAX_LOCAL_VARS) {
                SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            SVM_INIT_POP(a);
            vm->vars[slot] = a;
            break;
        }
        case OP_ABS:
        case OP_NOT:
            SVM_INIT_POP(a);
            if (svm_alu_unary(op, a, &r) != 0) {
                SVM_INIT_FAULT(SVM_ERR_BAD_OPCODE);
            }
            SVM_INIT_PUSH(r);
            break;
        case OP_CLAMP:
            SVM_INIT_POP3(a, b, c);
            r = a; /* x */
            if (r < b) {
                r = b; /* min */
            }
            if (r > c) {
                r = c; /* max */
            }
            SVM_INIT_PUSH(r);
            break;
        case OP_ADD:
        case OP_SUB:
        case OP_MUL:
        case OP_DIV:
        case OP_MOD:
        case OP_MIN:
        case OP_MAX:
        case OP_LT:
        case OP_GT:
        case OP_LE:
        case OP_GE:
        case OP_EQ:
        case OP_NE:
        case OP_AND:
        case OP_OR: {
            int arc;
            SVM_INIT_POP2(a, b);
            arc = svm_alu_binary(op, a, b, &r);
            if (arc != 0) {
                SVM_INIT_FAULT(arc);
            }
            SVM_INIT_PUSH(r);
            break;
        }
        /* Everything below is forbidden in the init segment: control flow,
         * waiting, external I/O, permission-gated reads/writes. */
        case OP_JZ:
        case OP_JNZ:
        case OP_JMP:
        case OP_YIELD:
        case OP_STOP:
        case OP_HALT:
        case OP_LD_IN:
        case OP_LD_FLAG:
        case OP_WR:
        case OP_EMIT:
        default:
            SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);
            break;
        }
    }

    if (sp != 0) {
        /* init must be stack balanced (a value left behind means the init
         * segment is not a well formed straight-line program). */
        SVM_INIT_FAULT(SVM_ERR_CORRUPT_BODY);
    }
    vm->sp = 0u;
    vm->pc = 0u;
    vm->wake_ms = 0u;
    vm->stopped = 0u;
    vm->last_steps = steps;
    vm->total_steps += steps;
    vm->initialized = 1u;
    return SVM_RET_OK;
}

#undef SVM_INIT_FAULT
#undef SVM_INIT_PUSH
#undef SVM_INIT_POP
#undef SVM_INIT_POP2
#undef SVM_INIT_POP3
#undef SVM_INIT_DEC_U
#undef SVM_INIT_DEC_S

/* ------------------------------------------------------------------------- */
/* main segment: one tick                                                    */
/* ------------------------------------------------------------------------- */

#define SVM_TICK_FAULT(code_)                    \
    do {                                         \
        vm->pc = 0u;                             \
        vm->sp = 0u;                             \
        vm->wake_ms = 0u;                        \
        vm->last_steps = steps;                  \
        vm->total_steps += steps;                \
        return (code_);                          \
    } while (0)

#define SVM_TICK_PUSH(v_)                          \
    do {                                           \
        if (sp >= (uint16_t)MAX_STACK_DEPTH) {     \
            SVM_TICK_FAULT(SVM_ERR_STACK_OVERFLOW);\
        }                                          \
        stk[sp] = (v_);                            \
        sp = (uint16_t)(sp + 1u);                  \
    } while (0)

#define SVM_TICK_POP(dst_)                          \
    do {                                            \
        if (sp < 1u) {                              \
            SVM_TICK_FAULT(SVM_ERR_STACK_UNDERFLOW);\
        }                                           \
        sp = (uint16_t)(sp - 1u);                   \
        (dst_) = stk[sp];                           \
    } while (0)

#define SVM_TICK_POP2(a_, b_)                        \
    do {                                             \
        if (sp < 2u) {                               \
            SVM_TICK_FAULT(SVM_ERR_STACK_UNDERFLOW); \
        }                                            \
        sp = (uint16_t)(sp - 1u);                    \
        (b_) = stk[sp];                              \
        sp = (uint16_t)(sp - 1u);                    \
        (a_) = stk[sp];                              \
    } while (0)

#define SVM_TICK_POP3(a_, b_, c_)                    \
    do {                                             \
        if (sp < 3u) {                               \
            SVM_TICK_FAULT(SVM_ERR_STACK_UNDERFLOW); \
        }                                            \
        sp = (uint16_t)(sp - 1u);                    \
        (c_) = stk[sp];                              \
        sp = (uint16_t)(sp - 1u);                    \
        (b_) = stk[sp];                              \
        sp = (uint16_t)(sp - 1u);                    \
        (a_) = stk[sp];                              \
    } while (0)

#define SVM_TICK_DEC_U(dst_)                                                 \
    do {                                                                     \
        size_t pos_ = (size_t)pc;                                            \
        if (svm_decode_uvarint(mc, mlen, &pos_, &(dst_)) != 0) {             \
            SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);                            \
        }                                                                    \
        pc = (uint16_t)pos_;                                                 \
    } while (0)

#define SVM_TICK_DEC_S(dst_)                                                 \
    do {                                                                     \
        size_t pos_ = (size_t)pc;                                            \
        if (svm_decode_svarint(mc, mlen, &pos_, &(dst_)) != 0) {             \
            SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);                            \
        }                                                                    \
        pc = (uint16_t)pos_;                                                 \
    } while (0)

#define SVM_TICK_JUMP_TO(off_)                                               \
    do {                                                                     \
        uint16_t tgt_;                                                       \
        if (svm_jump_target(pc, (off_), vm->main_len, vm->allow_backward,    \
                            &tgt_) != 0) {                                   \
            SVM_TICK_FAULT(SVM_ERR_PC_OUT_OF_RANGE);                         \
        }                                                                    \
        pc = tgt_;                                                           \
    } while (0)

int safevm_run_tick(SvmContext *vm, const InputImage *in, OutputImage *out,
                    uint32_t now_ms)
{
    const uint8_t *mc;
    size_t mlen;
    int32_t *stk;
    uint16_t pc;
    uint16_t sp;
    uint32_t steps = 0;

    if (vm == NULL || in == NULL || out == NULL) {
        return SVM_ERR_CORRUPT_BODY;
    }
    svm_vm_tick_wr_mask = 0u;
    vm->last_steps = 0u;

    /* Already stopped: keep the final output, execute nothing. */
    if (vm->stopped != 0u) {
        return SVM_RET_DONE;
    }
    /* Suspended by a previous YIELD: resume only when the wake time arrived. */
    if (vm->wake_ms != 0u) {
        if ((int32_t)(now_ms - vm->wake_ms) < 0) {
            return SVM_RET_WAITING;
        }
        vm->wake_ms = 0u;
    }

    mc = vm->main_code;
    mlen = (size_t)vm->main_len;
    stk = vm->stack;
    pc = vm->pc;
    sp = vm->sp;

    if (mc == NULL || mlen == 0u) {
        SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
    }
    if (sp > (uint16_t)MAX_STACK_DEPTH) {
        SVM_TICK_FAULT(SVM_ERR_STACK_OVERFLOW);
    }
    if (pc >= mlen) {
        if (pc > mlen) {
            SVM_TICK_FAULT(SVM_ERR_PC_OUT_OF_RANGE);
        }
        /* pc == main_len: natural fall-off at tick start (e.g. resumed YIELD
         * at the very end of the main segment). */
        vm->pc = 0u;
        vm->sp = 0u;
        vm->last_steps = 0u;
        return SVM_RET_OK;
    }
    for (;;) {
        uint8_t op;
        int32_t a, b, c, r;
        int arc;

        if ((size_t)pc >= mlen) {
            /* fall-off the end of main: normal tick end, pc resets for the
             * next period so a script without `stop` repeats naturally. */
            vm->pc = 0u;
            vm->sp = 0u;
            vm->last_steps = steps;
            vm->total_steps += steps;
            return SVM_RET_OK;
        }
        op = mc[pc];
        pc = (uint16_t)(pc + 1u);
        steps++;
        if (steps > (uint32_t)vm->max_steps) {
            SVM_TICK_FAULT(SVM_ERR_STEP_BUDGET);
        }
        switch (op) {
        case OP_NOP:
            break;
        case OP_PUSH:
            SVM_TICK_DEC_S(a);
            SVM_TICK_PUSH(a);
            break;
        case OP_LD: {
            uint32_t slot;
            SVM_TICK_DEC_U(slot);
            if (slot >= MAX_LOCAL_VARS) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            SVM_TICK_PUSH(vm->vars[slot]);
            break;
        }
        case OP_ST: {
            uint32_t slot;
            SVM_TICK_DEC_U(slot);
            if (slot >= MAX_LOCAL_VARS) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            SVM_TICK_POP(a);
            vm->vars[slot] = a;
            break;
        }
        case OP_LD_IN: {
            uint32_t fid;
            uint32_t bit_idx;
            SVM_TICK_DEC_U(fid);
            if (fid >= IN_FIELD_COUNT) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            /* Extended fids reuse the existing host input capability bits
             * (see svm_in_cap_base / IN_CAP_BASE_FID), so a single capability
             * grants exactly the same physical quantity family. */
            bit_idx = svm_in_cap_base(fid);
            if (vm->skip_caps == 0u &&
                (vm->caps_read & (1u << bit_idx)) == 0u) {
                SVM_TICK_FAULT(SVM_ERR_CAP_DENIED);
            }
            switch (fid) {
            case 0u:
                a = in->pitch_cdeg;
                break;
            case 1u:
                a = in->roll_cdeg;
                break;
            case 2u:
                a = in->acc_mg;
                break;
            case 3u:
                a = in->gyro_z_dps10;
                break;
            case 4u:
                a = in->ext_lux;
                break;
            case 5u:
                a = (int32_t)in->tick_ms; /* uptime/tick milliseconds */
                break;
            default:
                /* fid 6..15 are host-published observation registers. */
                a = svm_ext_inputs[fid];
                break;
            }
            SVM_TICK_PUSH(a);
            break;
        }
        case OP_LD_FLAG: {
            uint32_t bid;
            SVM_TICK_DEC_U(bid);
            if (bid >= FLAG_ID_COUNT) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            if (vm->skip_caps == 0u &&
                (vm->caps_read & SVM_CAP_FLAG_BIT(bid)) == 0u) {
                SVM_TICK_FAULT(SVM_ERR_CAP_DENIED);
            }
            a = ((in->flags >> bid) & 1u) ? 1 : 0;
            SVM_TICK_PUSH(a);
            break;
        }
        case OP_WR: {
            uint32_t cap;
            SVM_TICK_DEC_U(cap);
            if (cap >= WR_CAP_COUNT) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            if (vm->skip_caps == 0u &&
                (vm->caps_write & (1u << cap)) == 0u) {
                SVM_TICK_FAULT(SVM_ERR_CAP_DENIED);
            }
            SVM_TICK_POP(a);
            svm_vm_tick_wr_mask |= (1u << cap);
            switch (cap) {
            case 0u:
                out->servo1_cdeg = a;
                break;
            case 1u:
                out->servo2_cdeg = a;
                break;
            case 2u:
                out->led_on_mask = (uint32_t)a;
                break;
            case 3u:
                out->led_blink_mask = (uint32_t)a;
                break;
            case 4u:
                out->alarm_level = a;
                break;
            case 5u:
                out->event_code = (uint32_t)a;
                break;
            case 6u:
                out->param_id = (uint32_t)a;
                break;
            default:
                out->param_value = a;
                break;
            }
            break;
        }
        case OP_EMIT: {
            uint32_t ev;
            SVM_TICK_DEC_U(ev);
            if (ev > EMIT_MAX_EVENT_ID) {
                SVM_TICK_FAULT(SVM_ERR_CORRUPT_BODY);
            }
            if (vm->skip_caps == 0u &&
                (vm->caps_write & SVM_CAP_EMIT_FLAG) == 0u) {
                SVM_TICK_FAULT(SVM_ERR_CAP_DENIED);
            }
            out->event_code = ev;
            break;
        }
        case OP_ABS:
        case OP_NOT:
            SVM_TICK_POP(a);
            if (svm_alu_unary(op, a, &r) != 0) {
                SVM_TICK_FAULT(SVM_ERR_BAD_OPCODE);
            }
            SVM_TICK_PUSH(r);
            break;
        case OP_CLAMP:
            /* stack (bottom..top) = x, min, max */
            SVM_TICK_POP3(a, b, c);
            r = a;
            if (r < b) {
                r = b;
            }
            if (r > c) {
                r = c;
            }
            SVM_TICK_PUSH(r);
            break;
        case OP_ADD:
        case OP_SUB:
        case OP_MUL:
        case OP_DIV:
        case OP_MOD:
        case OP_MIN:
        case OP_MAX:
        case OP_LT:
        case OP_GT:
        case OP_LE:
        case OP_GE:
        case OP_EQ:
        case OP_NE:
        case OP_AND:
        case OP_OR:
            SVM_TICK_POP2(a, b);
            arc = svm_alu_binary(op, a, b, &r);
            if (arc != 0) {
                SVM_TICK_FAULT(arc);
            }
            SVM_TICK_PUSH(r);
            break;
        case OP_JZ: {
            int32_t off;
            SVM_TICK_DEC_S(off);
            SVM_TICK_POP(a);
            if (a == 0) {
                SVM_TICK_JUMP_TO(off);
            }
            break;
        }
        case OP_JNZ: {
            int32_t off;
            SVM_TICK_DEC_S(off);
            SVM_TICK_POP(a);
            if (a != 0) {
                SVM_TICK_JUMP_TO(off);
            }
            break;
        }
        case OP_JMP: {
            int32_t off;
            SVM_TICK_DEC_S(off);
            SVM_TICK_JUMP_TO(off);
            break;
        }
        case OP_YIELD: {
            uint32_t ms;
            SVM_TICK_DEC_U(ms);
            if (ms == 0u) {
                ms = 1u;
            } else if (ms > MAX_YIELD_MS) {
                ms = MAX_YIELD_MS;
            }
            vm->wake_ms = now_ms + ms;
            vm->pc = pc; /* resume after the YIELD operand */
            vm->sp = 0u; /* suspension boundary is always an empty stack */
            vm->last_steps = steps;
            vm->total_steps += steps;
            return SVM_RET_YIELDED;
        }
        case OP_STOP:
            vm->stopped = 1u;
            vm->pc = 0u;
            vm->sp = 0u;
            vm->last_steps = steps;
            vm->total_steps += steps;
            return SVM_RET_DONE;
        case OP_HALT:
            vm->pc = 0u;
            vm->sp = 0u;
            vm->last_steps = steps;
            vm->total_steps += steps;
            return SVM_RET_OK;
        default:
            SVM_TICK_FAULT(SVM_ERR_BAD_OPCODE);
            break;
        }
    }
}

#undef SVM_TICK_FAULT
#undef SVM_TICK_PUSH
#undef SVM_TICK_POP
#undef SVM_TICK_POP2
#undef SVM_TICK_POP3
#undef SVM_TICK_DEC_U
#undef SVM_TICK_DEC_S
#undef SVM_TICK_JUMP_TO
