/* SafeVM load-time static validator (pure C99).
 *
 * Implements the checks described in trustlogic/runtime_c/include/safevm.h and
 * trustlogic/spec/wire_and_semantics.md section 4:
 *   - body header sanity (u16_le init_len), body_len limit, max_steps range
 *   - init segment: straight-line, pure value-stack instructions only,
 *     var slots < 8, stack balanced/within [0,16], per-tick step budget
 *   - main segment: opcode/operand well-formedness, operand ranges, capability
 *     bitmaps (unless skip_caps), exact instruction-boundary jump targets,
 *     forward-only jumps (unless allow_backward), and for the product mode a
 *     single-pass DAG dataflow that proves stack-height consistency and the
 *     worst-case per-segment step count.
 *
 * Memory notes (important for the Cortex-M3 budget):
 *   - It is called at load time from a single thread; it is explicitly NOT
 *     re-entrant and keeps its scratch space in file-scope static arrays to
 *     keep the stack frame tiny (< 200 bytes).
 *   - Static work area: boundary bitmap 96B + reached bitmap 96B +
 *     sp_at 768B + steps_at 1536B = 2496 bytes of .bss.
 */
#include <string.h>

#include "safevm.h"

#define VAL_BITS (PKG_MAX_BODY / 8u) /* 96 bytes of bitmap for 768 offsets */

static uint8_t g_boundary[VAL_BITS];              /* instruction start offsets */
static uint8_t g_reached[VAL_BITS];               /* reachable offsets        */
static int8_t g_sp_at[PKG_MAX_BODY];              /* stack height on entry    */
static uint16_t g_steps_at[PKG_MAX_BODY];         /* steps before instruction */

/* ------------------------------------------------------------------------- */
/* Bitmap helpers                                                            */
/* ------------------------------------------------------------------------- */
static void bits_clear(uint8_t *bits)
{
    memset(bits, 0, (size_t)VAL_BITS);
}

static void bit_set(uint8_t *bits, size_t idx)
{
    if (idx < (size_t)PKG_MAX_BODY) {
        bits[idx >> 3] = (uint8_t)(bits[idx >> 3] | (uint8_t)(1u << (idx & 7u)));
    }
}

static int bit_get(const uint8_t *bits, size_t idx)
{
    if (idx >= (size_t)PKG_MAX_BODY) {
        return 0;
    }
    return (bits[idx >> 3] & (uint8_t)(1u << (idx & 7u))) != 0u;
}

/* ------------------------------------------------------------------------- */
/* Instruction decoding                                                      */
/* ------------------------------------------------------------------------- */
typedef struct {
    uint8_t op;
    size_t next;   /* offset of the following instruction */
    uint32_t uarg; /* uvarint operand (valid for uvarint opcodes) */
    int32_t sarg;  /* svarint operand (valid for svarint opcodes) */
} Insn;

/* Returns 0 on success, -1 on truncated operand, -2 on unknown opcode. */
static int val_decode(const uint8_t *code, size_t len, size_t pc, Insn *out)
{
    uint8_t op;
    size_t pos;

    if (pc >= len) {
        return -2;
    }
    op = code[pc];
    out->op = op;
    out->uarg = 0u;
    out->sarg = 0;
    pos = pc + 1u;
    switch (op) {
    case OP_NOP:
    case OP_ADD:
    case OP_SUB:
    case OP_MUL:
    case OP_DIV:
    case OP_MOD:
    case OP_ABS:
    case OP_MIN:
    case OP_MAX:
    case OP_CLAMP:
    case OP_LT:
    case OP_GT:
    case OP_LE:
    case OP_GE:
    case OP_EQ:
    case OP_NE:
    case OP_AND:
    case OP_OR:
    case OP_NOT:
    case OP_STOP:
    case OP_HALT:
        out->next = pos;
        return 0;
    case OP_PUSH:
        if (svm_decode_svarint(code, len, &pos, &out->sarg) != 0) {
            return -1;
        }
        out->next = pos;
        return 0;
    case OP_JZ:
    case OP_JNZ:
    case OP_JMP:
        if (svm_decode_svarint(code, len, &pos, &out->sarg) != 0) {
            return -1;
        }
        out->next = pos;
        return 0;
    case OP_LD:
    case OP_ST:
    case OP_LD_IN:
    case OP_LD_FLAG:
    case OP_WR:
    case OP_EMIT:
    case OP_YIELD:
        if (svm_decode_uvarint(code, len, &pos, &out->uarg) != 0) {
            return -1;
        }
        out->next = pos;
        return 0;
    default:
        return -2;
    }
}

/* Stack effect: pops consumed then pushes produced. */
static void val_stack_effect(uint8_t op, int *pops, int *pushes)
{
    switch (op) {
    case OP_NOP:
        *pops = 0;
        *pushes = 0;
        break;
    case OP_PUSH:
    case OP_LD:
    case OP_LD_IN:
    case OP_LD_FLAG:
        *pops = 0;
        *pushes = 1;
        break;
    case OP_ST:
    case OP_WR:
    case OP_JZ:
    case OP_JNZ:
        *pops = 1;
        *pushes = 0;
        break;
    case OP_ABS:
    case OP_NOT:
        *pops = 1;
        *pushes = 1;
        break;
    case OP_CLAMP:
        *pops = 3;
        *pushes = 1;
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
        *pops = 2;
        *pushes = 1;
        break;
    default: /* JMP, YIELD, STOP, HALT, EMIT */
        *pops = 0;
        *pushes = 0;
        break;
    }
}

/* ------------------------------------------------------------------------- */
/* init segment (linear, pure value-stack instructions only)                 */
/* ------------------------------------------------------------------------- */
static int val_check_init(const uint8_t *code, size_t len, uint16_t max_steps)
{
    size_t pc = 0;
    int sp = 0;
    uint32_t steps = 0;

    while (pc < len) {
        Insn ins;
        int rc = val_decode(code, len, pc, &ins);
        int pops;
        int pushes;

        if (rc == -1) {
            return SVM_VAL_TRUNC_OPERAND;
        }
        if (rc == -2) {
            return SVM_VAL_BAD_OPCODE;
        }
        switch (ins.op) {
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
            return SVM_VAL_INIT_OP_FORBIDDEN;
        default:
            break;
        }
        if ((ins.op == OP_LD || ins.op == OP_ST) && ins.uarg >= MAX_LOCAL_VARS) {
            return SVM_VAL_VAR_RANGE;
        }
        val_stack_effect(ins.op, &pops, &pushes);
        if (pops > sp) {
            return SVM_VAL_STACK_UNDERFLOW;
        }
        sp = sp - pops + pushes;
        if (sp > (int)MAX_STACK_DEPTH) {
            return SVM_VAL_STACK_OVERFLOW;
        }
        steps++;
        if (steps > (uint32_t)max_steps) {
            return SVM_VAL_STEP_BUDGET;
        }
        pc = ins.next;
    }
    if (sp != 0) {
        return SVM_VAL_STACK_AT_YIELD; /* init segment must end balanced */
    }
    return SVM_VAL_OK;
}

/* ------------------------------------------------------------------------- */
/* main segment: linear pass (opcode / operand / range / cap / jump target)  */
/* ------------------------------------------------------------------------- */
static int val_check_main_linear(const uint8_t *code, size_t len,
                                 uint8_t allow_backward, uint8_t skip_caps,
                                 uint32_t caps_read, uint32_t caps_write)
{
    size_t pc;
    int rc;

    /* Pass A: decode every instruction, record boundaries, check operands. */
    bits_clear(g_boundary);
    pc = 0;
    while (pc < len) {
        Insn ins;
        rc = val_decode(code, len, pc, &ins);
        if (rc == -1) {
            return SVM_VAL_TRUNC_OPERAND;
        }
        if (rc == -2) {
            return SVM_VAL_BAD_OPCODE;
        }
        bit_set(g_boundary, pc);
        switch (ins.op) {
        case OP_LD:
        case OP_ST:
            if (ins.uarg >= MAX_LOCAL_VARS) {
                return SVM_VAL_VAR_RANGE;
            }
            break;
        case OP_LD_IN:
            if (ins.uarg >= IN_FIELD_COUNT) {
                return SVM_VAL_IN_RANGE_OR_CAP;
            }
            /* Extended fids 6..15 reuse the InputImage capability bits through
             * the exact same mapping as OP_LD_IN at runtime (svm_in_cap_base),
             * so the validator and the VM can never disagree about permission. */
            if (skip_caps == 0u &&
                (caps_read & (1u << svm_in_cap_base(ins.uarg))) == 0u) {
                return SVM_VAL_IN_RANGE_OR_CAP;
            }
            break;
        case OP_LD_FLAG:
            if (ins.uarg >= FLAG_ID_COUNT) {
                return SVM_VAL_IN_RANGE_OR_CAP;
            }
            if (skip_caps == 0u &&
                (caps_read & SVM_CAP_FLAG_BIT(ins.uarg)) == 0u) {
                return SVM_VAL_IN_RANGE_OR_CAP;
            }
            break;
        case OP_WR:
            if (ins.uarg >= WR_CAP_COUNT) {
                return SVM_VAL_OUT_RANGE_OR_CAP;
            }
            if (skip_caps == 0u &&
                (caps_write & (1u << ins.uarg)) == 0u) {
                return SVM_VAL_OUT_RANGE_OR_CAP;
            }
            break;
        case OP_EMIT:
            if (ins.uarg > EMIT_MAX_EVENT_ID) {
                return SVM_VAL_OUT_RANGE_OR_CAP;
            }
            if (skip_caps == 0u &&
                (caps_write & SVM_CAP_EMIT_FLAG) == 0u) {
                return SVM_VAL_OUT_RANGE_OR_CAP;
            }
            break;
        case OP_YIELD:
            if (ins.uarg == 0u || ins.uarg > MAX_YIELD_MS) {
                return SVM_VAL_BAD_PKG_FIELD;
            }
            break;
        default:
            break;
        }
        pc = ins.next;
    }

    /* Pass B: jump targets are checked against the complete boundary set. */
    pc = 0;
    while (pc < len) {
        Insn ins;
        rc = val_decode(code, len, pc, &ins);
        if (rc != 0) {
            return (rc == -1) ? SVM_VAL_TRUNC_OPERAND : SVM_VAL_BAD_OPCODE;
        }
        if (ins.op == OP_JZ || ins.op == OP_JNZ || ins.op == OP_JMP) {
            int64_t target = (int64_t)(int32_t)ins.next + (int64_t)ins.sarg;
            if (target < 0) {
                return SVM_VAL_JUMP_TARGET_INVALID;
            }
            if (allow_backward == 0u && target < (int64_t)ins.next) {
                return SVM_VAL_JUMP_BACKWARD;
            }
            if (target > (int64_t)len) {
                return SVM_VAL_JUMP_TARGET_INVALID;
            }
            if (target < (int64_t)len &&
                !bit_get(g_boundary, (size_t)target)) {
                return SVM_VAL_JUMP_TARGET_INVALID;
            }
        }
        pc = ins.next;
    }
    return SVM_VAL_OK;
}

/* ------------------------------------------------------------------------- */
/* main segment: forward-edge DAG dataflow (stack merge + step budget)       */
/* ------------------------------------------------------------------------- */

/* Merge a forward edge into instruction boundary 'idx'.
 * All edges in product mode go to strictly larger offsets, so by the time the
 * linear scan reaches 'idx' every predecessor has already been merged. */
static int val_merge(size_t idx, int32_t sp, uint32_t steps)
{
    if (idx >= (size_t)PKG_MAX_BODY) {
        return SVM_VAL_JUMP_TARGET_INVALID;
    }
    if (!bit_get(g_reached, idx)) {
        bit_set(g_reached, idx);
        g_sp_at[idx] = (int8_t)sp;
        g_steps_at[idx] = (uint16_t)steps; /* caller guarantees <= 2000 */
        return SVM_VAL_OK;
    }
    if ((int32_t)g_sp_at[idx] != sp) {
        return SVM_VAL_STACK_MERGE;
    }
    if (steps > (uint32_t)g_steps_at[idx]) {
        g_steps_at[idx] = (uint16_t)steps;
    }
    return SVM_VAL_OK;
}

static int val_check_main_dp(const uint8_t *code, size_t len, uint16_t max_steps)
{
    size_t pc;

    bits_clear(g_reached);
    g_sp_at[0] = 0;
    g_steps_at[0] = 0;
    bit_set(g_reached, 0);

    pc = 0;
    while (pc < len) {
        Insn ins;
        int rc = val_decode(code, len, pc, &ins);
        int pops;
        int pushes;
        int32_t sp_in;
        int32_t sp_out;
        uint32_t steps_in;
        uint32_t next_steps;

        if (rc == -1) {
            return SVM_VAL_TRUNC_OPERAND;
        }
        if (rc == -2) {
            return SVM_VAL_BAD_OPCODE;
        }
        if (!bit_get(g_reached, pc)) {
            pc = ins.next; /* statically unreachable code: nothing to prove */
            continue;
        }
        sp_in = (int32_t)g_sp_at[pc];
        steps_in = (uint32_t)g_steps_at[pc];
        val_stack_effect(ins.op, &pops, &pushes);
        if (pops > sp_in) {
            return SVM_VAL_STACK_UNDERFLOW;
        }
        sp_out = sp_in - pops + pushes;
        if (sp_out > (int32_t)MAX_STACK_DEPTH) {
            return SVM_VAL_STACK_OVERFLOW;
        }
        next_steps = steps_in + 1u; /* this instruction itself costs 1 step */
        if (next_steps > (uint32_t)max_steps) {
            return SVM_VAL_STEP_BUDGET;
        }

        switch (ins.op) {
        case OP_YIELD:
            /* Suspension boundary requires an empty stack; execution resumes at
             * the next boundary with a fresh per-tick step budget (the runtime
             * resets its segment counter every non-suspended segment). */
            if (sp_in != 0) {
                return SVM_VAL_STACK_AT_YIELD;
            }
            if (ins.next < len) {
                rc = val_merge(ins.next, 0, 0u);
                if (rc != SVM_VAL_OK) {
                    return rc;
                }
            }
            break;
        case OP_STOP:
        case OP_HALT:
            /* Terminator: no fall-through edge, stack must be empty. */
            if (sp_in != 0) {
                return SVM_VAL_STACK_AT_YIELD;
            }
            break;
        case OP_JMP:
        case OP_JZ:
        case OP_JNZ: {
            int64_t target = (int64_t)(int32_t)ins.next + (int64_t)ins.sarg;
            if (target < 0 || target > (int64_t)len) {
                return SVM_VAL_JUMP_TARGET_INVALID;
            }
            if (target < (int64_t)len) {
                if (!bit_get(g_boundary, (size_t)target)) {
                    return SVM_VAL_JUMP_TARGET_INVALID;
                }
                rc = val_merge((size_t)target, sp_out, next_steps);
                if (rc != SVM_VAL_OK) {
                    return rc;
                }
            } else if (sp_out != 0) {
                return SVM_VAL_STACK_AT_YIELD; /* jumped to segment end */
            }
            if (ins.op != OP_JMP) {
                /* conditional jump also falls through */
                if (ins.next >= len) {
                    if (sp_out != 0) {
                        return SVM_VAL_STACK_AT_YIELD;
                    }
                } else {
                    rc = val_merge(ins.next, sp_out, next_steps);
                    if (rc != SVM_VAL_OK) {
                        return rc;
                    }
                }
            }
            break;
        }
        default:
            if (ins.next >= len) {
                if (sp_out != 0) {
                    return SVM_VAL_STACK_AT_YIELD; /* fall-off with junk stack */
                }
            } else {
                rc = val_merge(ins.next, sp_out, next_steps);
                if (rc != SVM_VAL_OK) {
                    return rc;
                }
            }
            break;
        }
        pc = ins.next;
    }
    return SVM_VAL_OK;
}

/* ------------------------------------------------------------------------- */
/* Public API                                                                */
/* ------------------------------------------------------------------------- */
int safevm_validate_body(const uint8_t *body, size_t body_len,
                         uint16_t max_steps_per_tick, uint8_t allow_backward,
                         uint8_t skip_caps, uint32_t caps_read,
                         uint32_t caps_write)
{
    size_t init_len;
    size_t main_len;
    int rc;

    if (body == NULL) {
        return SVM_VAL_BAD_BODY_LEN;
    }
    if (body_len < 3u || body_len > (size_t)PKG_MAX_BODY) {
        return SVM_VAL_BAD_BODY_LEN;
    }
    if (max_steps_per_tick < 1u ||
        max_steps_per_tick > MAX_STEPS_PER_TICK_LIMIT) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    init_len = (size_t)((uint16_t)body[0] | ((uint16_t)body[1] << 8));
    if ((size_t)2u + init_len > body_len) {
        return SVM_VAL_BAD_BODY_LEN;
    }
    main_len = body_len - (size_t)2u - init_len;
    if (main_len < 1u) {
        return SVM_VAL_NO_MAIN_CODE;
    }
    if (main_len > (size_t)PKG_MAX_BODY) {
        return SVM_VAL_BAD_BODY_LEN; /* cannot happen, defensive */
    }

    rc = val_check_init(body + 2, init_len, max_steps_per_tick);
    if (rc != SVM_VAL_OK) {
        return rc;
    }
    rc = val_check_main_linear(body + 2 + init_len, main_len, allow_backward,
                               skip_caps, caps_read, caps_write);
    if (rc != SVM_VAL_OK) {
        return rc;
    }
    if (allow_backward == 0u) {
        rc = val_check_main_dp(body + 2 + init_len, main_len,
                               max_steps_per_tick);
        if (rc != SVM_VAL_OK) {
            return rc;
        }
    }
    /* allow_backward == 1 is the ablation mode: only the linear opcode /
     * operand / target-range checks above are guaranteed, the runtime step
     * budget bounds any backward loop at execution time. */
    return SVM_VAL_OK;
}

int safevm_validate_pkg_fields(const PkgHeader *hdr, const uint8_t *body,
                               uint32_t granted_caps_read,
                               uint32_t granted_caps_write)
{
    if (hdr == NULL) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->magic[0] != PKG_MAGIC_BYTE0 || hdr->magic[1] != PKG_MAGIC_BYTE1) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->format_ver != PKG_FORMAT_VERSION) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->abi_version != ABI_VERSION) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->target_node != 1u && hdr->target_node != 2u) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->period_code > 5u) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->body_len < 3u || hdr->body_len > PKG_MAX_BODY) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    if (hdr->max_steps_per_tick < 1u ||
        hdr->max_steps_per_tick > MAX_STEPS_PER_TICK_LIMIT) {
        return SVM_VAL_BAD_PKG_FIELD;
    }
    /* External ceiling check: a granted mask of 0 means "no ceiling check"
     * (the product loader that wants a hard ceiling must pass a nonzero mask,
     * typically 0xFFFFFFFF for permissive or a narrow bitmap for production).
     * The two sides are checked independently. */
    if (granted_caps_read != 0u &&
        (hdr->caps_read & ~granted_caps_read) != 0u) {
        return SVM_VAL_EXT_CAP_DENIED;
    }
    if (granted_caps_write != 0u &&
        (hdr->caps_write & ~granted_caps_write) != 0u) {
        return SVM_VAL_EXT_CAP_DENIED;
    }
    if (body == NULL) {
        return SVM_VAL_BAD_BODY_LEN;
    }
    return safevm_validate_body(body, (size_t)hdr->body_len,
                                hdr->max_steps_per_tick, 0u, 0u,
                                hdr->caps_read, hdr->caps_write);
}
