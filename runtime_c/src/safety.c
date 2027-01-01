/* SafeVM host-side Safety Kernel — exact implementation of the frozen
 * pseudocode in trustlogic/spec/wire_and_semantics.md section 5.
 *
 * The kernel is the last line of defence: it runs on every control tick no
 * matter what the VM returned, and it owns the physical output envelope.
 * Pure C99, no malloc, no hardware access.
 */
#include "safevm.h"

static int32_t clamp_i32(int32_t v, int32_t lo, int32_t hi)
{
    if (v < lo) {
        return lo;
    }
    if (v > hi) {
        return hi;
    }
    return v;
}

static int32_t max_i32(int32_t a, int32_t b)
{
    return (a > b) ? a : b;
}

/* clamp into [MIN,MAX] then around the previous approved position by at most
 * max_step, then finally re-clamp into [MIN,MAX] (per the frozen pseudocode). */
static int32_t clamp_slew(int32_t v, int32_t last, uint32_t max_step)
{
    int32_t step = (int32_t)max_step;

    v = clamp_i32(v, (int32_t)SAFETY_SERVO_MIN_CDEG,
                  (int32_t)SAFETY_SERVO_MAX_CDEG);
    v = clamp_i32(v, last - step, last + step);
    return clamp_i32(v, (int32_t)SAFETY_SERVO_MIN_CDEG,
                     (int32_t)SAFETY_SERVO_MAX_CDEG);
}

void safety_init_state(SafetyState *st)
{
    if (st == NULL) {
        return;
    }
    st->last_servo1_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
    st->last_servo2_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
    /* Start "long ago" so the very first nonzero event is not suppressed by
     * the 500 ms cooldown (0xFFFFFFFF - 1000000 per the frozen spec). */
    st->last_event_ms = 0xFFFFFFFFu - 1000000u;
    st->tilt_warn_cdeg = 2000u; /* default 20.00 deg */
    st->reject_events = 0u;
    st->override_active = 0u;
    st->target_s1_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
    st->target_s2_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
    st->use_vm_wr_mask = 0u;
}

void safety_apply(const InputImage *in, OutputImage *out, uint32_t now_ms,
                  uint32_t period_ms, SafetyState *st,
                  uint8_t *safety_modified)
{
    OutputImage orig;
    uint32_t p_ms;
    uint32_t max_step;
    int32_t estop;
    int32_t stale;
    int32_t mpu_bad;
    int32_t modified;

    if (in == NULL || out == NULL || st == NULL) {
        if (safety_modified != NULL) {
            *safety_modified = 0u;
        }
        return;
    }

    /* Snapshot by field (never memcmp a struct that could contain padding). */
    orig.servo1_cdeg = out->servo1_cdeg;
    orig.servo2_cdeg = out->servo2_cdeg;
    orig.led_on_mask = out->led_on_mask;
    orig.led_blink_mask = out->led_blink_mask;
    orig.alarm_level = out->alarm_level;
    orig.event_code = out->event_code;
    orig.param_id = out->param_id;
    orig.param_value = out->param_value;

    p_ms = period_ms;
    if (p_ms < 1u) {
        p_ms = 1u;
    }
    if (p_ms > 1000u) {
        p_ms = 1000u;
    }
    /* 300 cdeg per 20 ms, scaled by the actual period; 300 * 1000 fits u32. */
    max_step = (uint32_t)SAFETY_SLEW_MAX_CDEG_PER_20MS * p_ms / 20u;
    if (max_step < 1u) {
        max_step = 1u;
    }

    /* Non-motion envelope clamps first. */
    out->led_on_mask = out->led_on_mask & 0x0Fu;
    out->led_blink_mask = out->led_blink_mask & 0x0Fu;
    out->alarm_level = clamp_i32(out->alarm_level, 0, 3);

    estop = (in->flags & (uint32_t)IN_FLAG_BTN1) != 0u;
    stale = (in->flags & (uint32_t)IN_FLAG_MPU_STALE) != 0u;
    mpu_bad = (in->flags & (uint32_t)IN_FLAG_MPU_OK) == 0u;

    if (estop || stale || mpu_bad) {
        /* Interlock: force the safe pose but never jump discontinuously. */
        st->override_active = 1u;
        st->target_s1_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
        st->target_s2_cdeg = (int32_t)SAFETY_SERVO_HOME_CDEG;
        out->servo1_cdeg = clamp_slew((int32_t)SAFETY_SERVO_HOME_CDEG,
                                      st->last_servo1_cdeg, max_step);
        out->servo2_cdeg = clamp_slew((int32_t)SAFETY_SERVO_HOME_CDEG,
                                      st->last_servo2_cdeg, max_step);
        out->alarm_level = max_i32(out->alarm_level, 2);
        out->led_blink_mask |= 0x02u;
        if (estop) {
            out->alarm_level = 3;
            out->led_blink_mask = 0x0Fu;
        }
        /* Parameter change requests are ignored while interlocked. */
    } else {
        st->override_active = 0u;
        if (st->use_vm_wr_mask != 0u) {
            /* Script-driven goal tracking: update target only on channels the VM
             * explicitly wrote this tick (or in the first tick). During YIELD waits
             * with no new write, slew smoothly continues toward the last target
             * instead of freezing after a single safety step. */
            uint32_t m = svm_vm_tick_wr_mask;
            /* Consume wr_mask so non-VM control ticks (e.g. 20ms safety tick vs 50ms VM tick)
             * do NOT re-use yesterday's write mask and overwrite goals with clamped positions. */
            svm_vm_tick_wr_mask = 0u;
            if ((m & 1u) != 0u || st->target_s1_cdeg == st->last_servo1_cdeg) {
                st->target_s1_cdeg = out->servo1_cdeg;
            }
            if ((m & 2u) != 0u) {
                st->target_s2_cdeg = out->servo2_cdeg;
            } else if (st->target_s2_cdeg == st->last_servo2_cdeg) {
                st->target_s2_cdeg = out->servo2_cdeg;
            }
            out->servo1_cdeg = clamp_slew(st->target_s1_cdeg, st->last_servo1_cdeg, max_step);
            out->servo2_cdeg = clamp_slew(st->target_s2_cdeg, st->last_servo2_cdeg, max_step);
        } else {
            out->servo1_cdeg = clamp_slew(out->servo1_cdeg,
                                         st->last_servo1_cdeg, max_step);
            out->servo2_cdeg = clamp_slew(out->servo2_cdeg,
                                          st->last_servo2_cdeg, max_step);
        }
        if (out->param_id == PARAM_TILT_WARN_CDEG) {
            st->tilt_warn_cdeg =
                (uint32_t)clamp_i32(out->param_value,
                                    (int32_t)SAFETY_PARAM_MIN_CDEG,
                                    (int32_t)SAFETY_PARAM_MAX_CDEG);
        }
    }

    /* Nonzero event cooldown: suppress event storms from the script. */
    if (out->event_code != 0u) {
        if ((uint32_t)(now_ms - st->last_event_ms) <
            (uint32_t)SAFETY_COOLDOWN_MS) {
            out->event_code = 0u;
        } else {
            st->last_event_ms = now_ms;
        }
    }

    st->last_servo1_cdeg = out->servo1_cdeg;
    st->last_servo2_cdeg = out->servo2_cdeg;

    modified = 0;
    if (out->servo1_cdeg != orig.servo1_cdeg ||
        out->servo2_cdeg != orig.servo2_cdeg ||
        out->led_on_mask != orig.led_on_mask ||
        out->led_blink_mask != orig.led_blink_mask ||
        out->alarm_level != orig.alarm_level ||
        out->event_code != orig.event_code ||
        out->param_id != orig.param_id ||
        out->param_value != orig.param_value) {
        modified = 1;
    }
    if (safety_modified != NULL) {
        *safety_modified = (uint8_t)modified;
    }
    if (modified) {
        st->reject_events += 1u;
    }
}
