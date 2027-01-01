/* Control task: fixed base tick driving SafeVM / C hook and Safety Kernel.
 *
 * Fixed 20 ms base tick. Every base tick refreshes the Safety Kernel and the
 * LEDs/PWM; on every script period boundary the active SafeVM (or the injected
 * C user_hook in L0/L1 mode, or the builtin safe default) produces a candidate
 * OutputImage which is then *always* passed through safety_apply().
 *
 * Fault semantics (spec S1.2 / S4):
 *   - trial (unconfirmed) script faults  -> immediate rollback to last confirmed
 *   - confirmed script faults 3x in a row -> fall back to the builtin logic
 */
#include <string.h>

#include "app_proto.h"
#include "app_state.h"
#include "board.h"
#include "fault.h"
#include "user_hook.h"

control_state_t g_ctl;
SemaphoreHandle_t g_state_mutex;

const uint16_t g_period_codes[PERIOD_CODE_COUNT] = {20u, 50u, 100u, 200u, 500u, 1000u};

static uint32_t s_next_vm_ms;

/* ------------------------------------------------- custom user report (254) */
/* A script publishes a user-defined number with `WR param_id=254` +
 * `WR param_value=<v>`.  The control task forwards it to the ESP32 bridge (and
 * therefore the PC) as a 12-byte little endian MSG_USER_REPORT payload:
 *   <int32 value><uint32 tick_ms><uint32 active_seq>
 * It is sent when the value changes (so short physical events are never lost)
 * and otherwise at most once per 200 ms (keep-alive for the PC side). */
#define USER_REPORT_MIN_PERIOD_MS 200u
static int32_t s_report_last_val;
static uint32_t s_report_last_ms;
static uint8_t s_report_seen;

/* --------------------------------------------------------------- locking  */

int app_lock(uint32_t timeout_ms) {
    if (g_state_mutex == 0) return -1;
    return (xSemaphoreTake(g_state_mutex, pdMS_TO_TICKS(timeout_ms)) == pdTRUE) ? 0 : -1;
}

void app_unlock(void) {
    if (g_state_mutex != 0) (void)xSemaphoreGive(g_state_mutex);
}

/* --------------------------------------------------- builtin safe default  */

/* No confirmed script (or after a fallback): hold the servos at home and make
 * the *native* tilt_warn_cdeg parameter observable on the onboard LED.  The
 * parameter can be changed by a script through set_tilt_warn()/WR param_id=1,
 * so a script-driven parameter change survives into this fallback behaviour. */
static void builtin_default_step(const InputImage *in, OutputImage *cand,
                                 const SafetyState *st) {
    cand->servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    cand->servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    cand->alarm_level = 0;
    cand->led_on_mask = 0;
    cand->led_blink_mask = 0;
    const int32_t warn = (int32_t)st->tilt_warn_cdeg;
    if (in->pitch_cdeg > warn || in->pitch_cdeg < -warn) {
        cand->led_blink_mask |= 0x01u; /* |pitch| beyond the whitelist: slow blink */
    }
}

/* -------------------------------------------------------- output mapping   */

static void apply_outputs(uint32_t now_ms) {
    const int32_t cdeg = g_ctl.cur_out.servo1_cdeg;
    int32_t us = (cdeg / 9) + 500; /* 9000 cdeg (90 deg) -> 1500 us */
    if (us < (int32_t)SERVO_PWM_MIN_US) us = (int32_t)SERVO_PWM_MIN_US;
    if (us > (int32_t)SERVO_PWM_MAX_US) us = (int32_t)SERVO_PWM_MAX_US;
    board_set_servo_us((uint16_t)us);

    const uint8_t blink = (uint8_t)(g_ctl.cur_out.led_blink_mask & 0x0Fu);
    const uint8_t on = (uint8_t)(g_ctl.cur_out.led_on_mask & 0x0Fu);
    const uint8_t phase = (uint8_t)(((now_ms / 250u) & 1u) ? 0xFFu : 0x00u);
    board_apply_leds((uint8_t)((on & (uint8_t)~blink) | (blink & phase)));
}

/* -------------------------------------------------------------- activation */

int ctl_activate(const uint8_t *pkg, uint32_t pkg_len, uint32_t seq, uint32_t slot,
                 uint8_t trial) {
    PkgHeader hdr;
    if (pkg == 0 || pkg_len < (PKG_HDR_SIZE + PKG_HMAC_SIZE)) return -1;
    memcpy(&hdr, pkg, sizeof(hdr));
    if (hdr.body_len == 0u || hdr.body_len > PKG_MAX_BODY) return -1;
    if ((uint32_t)hdr.body_len + PKG_HDR_SIZE + PKG_HMAC_SIZE > pkg_len) return -1;

    const uint8_t *body = pkg + PKG_HDR_SIZE;
    int rc = safevm_load(&g_ctl.active_vm, body, hdr.body_len, hdr.max_steps_per_tick,
                         0u /* allow_backward */, 0u /* skip_caps */, hdr.caps_read,
                         hdr.caps_write);
    if (rc != SVM_RET_OK) return -2;

    g_ctl.active_body = body;
    g_ctl.active_body_len = hdr.body_len;
    g_ctl.active_max_steps = hdr.max_steps_per_tick;
    g_ctl.active_caps_read = hdr.caps_read;
    g_ctl.active_caps_write = hdr.caps_write;
    g_ctl.active_seq = seq;
    g_ctl.active_slot = slot;
    g_ctl.active_loaded = 1;
    g_ctl.active_is_trial = trial ? 1u : 0u;
    g_ctl.period_ms = (hdr.period_code < PERIOD_CODE_COUNT)
                          ? (uint32_t)g_period_codes[hdr.period_code]
                          : (uint32_t)PERIOD_MS_DEFAULT;
    g_ctl.fault_streak = 0;
    g_ctl.state = TELEM_STATE_RUN;

    const uint32_t now = board_uptime_ms();
    safevm_reset_state(&g_ctl.active_vm);
    rc = safevm_init_vars(&g_ctl.active_vm, now);
    if (rc != SVM_RET_OK) {
        g_ctl.active_loaded = 0;
        return -3;
    }
    s_next_vm_ms = now;

    /* Keep an enabled shadow instance in sync with the newly active script. */
    if (g_ctl.shadow_enabled) {
        (void)ctl_set_shadow(1u);
    }
    return 0;
}

void ctl_use_builtin_default(uint32_t reason) {
    g_ctl.active_loaded = 0;
    g_ctl.active_body = 0;
    g_ctl.active_body_len = 0;
    g_ctl.active_is_trial = 0;
    g_ctl.active_slot = APP_SLOT_NONE;
    g_ctl.period_ms = SAFETY_DEFAULT_PERIOD_MS;
    g_ctl.fault_streak = 0;
    g_ctl.state = TELEM_STATE_RUN;
    s_next_vm_ms = board_uptime_ms();
    if (reason != 0u) {
        app_send_fault_event(EV_FALLBACK_DEFAULT, (uint16_t)g_ctl.vm_fault_cnt,
                             g_ctl.active_seq, reason);
    }
}

void ctl_rollback_locked(uint32_t reason) {
    script_store_t *store = pkg_ops_store();
    int32_t slot = (store != 0) ? script_store_best_confirmed(store) : -1;
    if (slot >= 0 && store->slot[slot].commit_ok) {
        const uint8_t *pkg = pkg_ops_pkg_ptr(slot);
        if (pkg != 0 &&
            ctl_activate(pkg, store->slot[slot].pkg_len, store->slot[slot].seq,
                         (uint32_t)slot, 0u) == 0) {
            g_ctl.rollback_cnt++;
            return;
        }
    }
    g_ctl.rollback_cnt++;
    ctl_use_builtin_default(reason);
}

void ctl_set_exec_mode(uint8_t mode) {
    if (mode > 1u) return;
    g_ctl.exec_mode = mode;
    const uint32_t now = board_uptime_ms();
    if (mode == 1u) {
        user_hook_reset();
    } else if (g_ctl.active_loaded) {
        safevm_reset_state(&g_ctl.active_vm);
        (void)safevm_init_vars(&g_ctl.active_vm, now);
        s_next_vm_ms = now;
    }
}

void ctl_set_test_mode(uint8_t on) {
    g_ctl.test_mode = on ? 1u : 0u;
    g_ctl.state = on ? (uint8_t)TELEM_STATE_TEST : (uint8_t)TELEM_STATE_RUN;
}

void ctl_set_test_input(const InputImage *in) {
    if (in == 0) return;
    g_ctl.test_in = *in;
    if (g_ctl.test_in.tick_ms == 0u) g_ctl.test_in.tick_ms = board_uptime_ms();
}

int ctl_set_shadow(uint8_t on) {
    const uint32_t now = board_uptime_ms();
    if (on == 0u) {
        g_ctl.shadow_enabled = 0;
        g_ctl.shadow_valid = 0;
        return 0;
    }
    if (!g_ctl.active_loaded || g_ctl.active_body == 0) return -1;
    int rc = safevm_load(&g_ctl.shadow_vm, g_ctl.active_body, g_ctl.active_body_len,
                         g_ctl.active_max_steps, 0u, 0u, g_ctl.active_caps_read,
                         g_ctl.active_caps_write);
    if (rc != SVM_RET_OK) return -2;
    safevm_reset_state(&g_ctl.shadow_vm);
    rc = safevm_init_vars(&g_ctl.shadow_vm, now);
    if (rc != SVM_RET_OK) return -3;
    g_ctl.shadow_body = g_ctl.active_body;
    g_ctl.shadow_body_len = g_ctl.active_body_len;
    g_ctl.shadow_max_steps = g_ctl.active_max_steps;
    g_ctl.shadow_caps_read = g_ctl.active_caps_read;
    g_ctl.shadow_caps_write = g_ctl.active_caps_write;
    g_ctl.shadow_loaded = 1;
    g_ctl.shadow_enabled = 1;
    g_ctl.shadow_valid = 0;
    g_ctl.shadow_out = g_ctl.cur_out;
    safety_init_state(&g_ctl.shadow_safety);
    return 0;
}

/* Load an explicit staged package (by seq, without activating it) into the
 * shadow VM instance on node B. Uses an internal body copy so subsequent slot
 * eviction/erase never invalidates the running shadow program. Physical PWM/LED
 * outputs continue to be driven only by g_ctl.cur_out (main script + Safety). */
int ctl_set_shadow_pkg(const uint8_t *pkg, uint32_t pkg_len, uint32_t seq) {
    PkgHeader hdr;
#if !NODE_IS_A
    static uint8_t s_shadow_body_copy[PKG_MAX_BODY];
#endif
    if (pkg == 0 || pkg_len < (PKG_HDR_SIZE + PKG_HMAC_SIZE)) return -1;
    memcpy(&hdr, pkg, sizeof(hdr));
    if (hdr.body_len == 0u || hdr.body_len > PKG_MAX_BODY) return -1;
    if ((uint32_t)hdr.body_len + PKG_HDR_SIZE + PKG_HMAC_SIZE > pkg_len) return -1;
#if NODE_IS_A
    /* Node A hosts the reference IMU; shadow candidates run directly on slot flash
     * pointer (caller guarantees slot stays intact during shadow window). */
    const uint8_t *body_ptr = pkg + PKG_HDR_SIZE;
#else
    /* Node B keeps an independent RAM copy of the candidate body so slot eviction
     * never corrupts an ongoing shadow trial. */
    memcpy(s_shadow_body_copy, pkg + PKG_HDR_SIZE, hdr.body_len);
    const uint8_t *body_ptr = s_shadow_body_copy;
#endif
    int rc = safevm_load(&g_ctl.shadow_vm, body_ptr, hdr.body_len,
                         hdr.max_steps_per_tick, 0u, 0u,
                         hdr.caps_read, hdr.caps_write);
    if (rc != SVM_RET_OK) return -2;
    safevm_reset_state(&g_ctl.shadow_vm);
    rc = safevm_init_vars(&g_ctl.shadow_vm, board_uptime_ms());
    if (rc != SVM_RET_OK) return -3;
    g_ctl.shadow_body = body_ptr;
    g_ctl.shadow_body_len = hdr.body_len;
    g_ctl.shadow_max_steps = hdr.max_steps_per_tick;
    g_ctl.shadow_caps_read = hdr.caps_read;
    g_ctl.shadow_caps_write = hdr.caps_write;
    g_ctl.shadow_loaded = 1;
    g_ctl.shadow_enabled = 1;
    g_ctl.shadow_valid = 0;
    g_ctl.shadow_out = g_ctl.cur_out;
    safety_init_state(&g_ctl.shadow_safety);
    (void)seq;
    return 0;
}

/* ------------------------------------------------------------ tick core    */

static void control_tick(uint32_t now) {
    /* Package install in progress: park the actuator, skip the VM entirely. */
    if (g_ctl.flash_busy) {
        g_ctl.cur_out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
        g_ctl.cur_out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
        g_ctl.cur_out.alarm_level = 0;
        g_ctl.cur_out.led_on_mask = 0x01u;
        g_ctl.cur_out.led_blink_mask = 0;
        g_ctl.safety.last_servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
        g_ctl.safety.last_servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
        g_ctl.state = TELEM_STATE_SAFE_HOLD;
        apply_outputs(now);
        return;
    }

    InputImage in_snap;
    app_sensor_snapshot(&in_snap);
    if (g_ctl.test_mode) {
        in_snap = g_ctl.test_in;
        if (in_snap.tick_ms == 0u) in_snap.tick_ms = now;
    } else {
        in_snap.tick_ms = now;
    }

    const int do_vm = ((int32_t)(now - s_next_vm_ms) >= 0) ? 1 : 0;
    OutputImage cand = g_ctl.cur_out;
    cand.param_id = PARAM_NONE;
    cand.event_code = 0;

    int ret = SVM_RET_WAITING;
    if (do_vm) {
        uint32_t period = (g_ctl.period_ms != 0u) ? g_ctl.period_ms
                                                  : (uint32_t)SAFETY_DEFAULT_PERIOD_MS;
        s_next_vm_ms = now + period;

        if (g_ctl.test_mode) {
            /* Replayed frames carry only the classic InputImage: derive the
             * extended registers exactly like the PC host run_trace does. */
            sensor_seed_ext_inputs(&in_snap, period);
        }
        /* dt_ms is the VM tick period, not the 20 ms IMU sampling interval:
         * the latest gyro/acc sample is integrated over the real control
         * period, and this is exactly the value the PC host run_trace derives
         * (dt_ms default = its period_ms argument), so board and host traces
         * stay bit-identical.  The sensor task publishes the raw sample
         * interval for telemetry/debugging; the control tick owns this fid. */
        svm_set_ext_input(IN_EXT_DT_MS, (int32_t)period);

        if (g_ctl.exec_mode == 1u) {
            /* L0/L1 baseline: full C user hook, no VM fault codes. */
            user_hook_tick(&in_snap, &cand, now);
            ret = SVM_RET_OK;
        } else if (g_ctl.active_loaded) {
            ret = safevm_run_tick(&g_ctl.active_vm, &in_snap, &cand, now);
        } else {
            builtin_default_step(&in_snap, &cand, &g_ctl.safety);
            ret = SVM_RET_OK;
        }
    }

    if (ret >= 100) {
        /* Discard this tick's VM output, keep the previous approved output. */
        cand = g_ctl.cur_out;
        cand.param_id = PARAM_NONE;
        cand.event_code = 0;
        g_ctl.vm_fault_cnt++;
        g_ctl.last_err = (uint32_t)ret;
        if (g_ctl.active_is_trial) {
            /* Trial script faulted: roll back immediately (same tick). */
            app_send_fault_event(EV_ROLLBACK_TRIAL, (uint16_t)g_ctl.vm_fault_cnt,
                                 g_ctl.active_seq, (uint32_t)ret);
            ctl_rollback_locked((uint32_t)ret);
        } else {
            g_ctl.fault_streak++;
            if (g_ctl.fault_streak >= VM_FAULT_STREAK_LIMIT) {
                ctl_use_builtin_default((uint32_t)ret);
            }
        }
        g_ctl.state = TELEM_STATE_SAFE_HOLD;
    } else if (do_vm) {
        g_ctl.fault_streak = 0;
    }

    uint8_t modified = 0;
    g_ctl.safety.use_vm_wr_mask = (g_ctl.exec_mode == 1u) ? 0u : 1u;
    safety_apply(&in_snap, &cand, now, CONTROL_BASE_PERIOD_MS, &g_ctl.safety, &modified);
    g_ctl.cur_out = cand;

    /* SLIR 2.0 custom user report (param_id 254): forward the script value. */
    if (g_ctl.cur_out.param_id == PARAM_USER_REPORT) {
        const int32_t val = g_ctl.cur_out.param_value;
        const int changed = (s_report_seen == 0u) || (val != s_report_last_val);
        if (changed ||
            (uint32_t)(now - s_report_last_ms) >= USER_REPORT_MIN_PERIOD_MS) {
            uint8_t buf[12];
            proto_put32(&buf[0], (uint32_t)val);
            proto_put32(&buf[4], now);
            proto_put32(&buf[8], g_ctl.active_seq);
            (void)app_send_frame(APP_UART_ESP32, MSG_USER_REPORT, ADDR_ESP32,
                                 (uint16_t)(now & 0xFFFFu), buf,
                                 (uint16_t)sizeof(buf));
            s_report_last_val = val;
            s_report_last_ms = now;
            s_report_seen = 1u;
        }
    }

    /* Shadow instance: same input, independent VM state, telemetry only. */
    if (do_vm && g_ctl.shadow_enabled && g_ctl.shadow_loaded) {
        OutputImage sc = g_ctl.shadow_out;
        sc.param_id = PARAM_NONE;
        sc.event_code = 0;
        uint8_t smod = 0;
        int sret = safevm_run_tick(&g_ctl.shadow_vm, &in_snap, &sc, now);
        if (sret < 100) {
            g_ctl.shadow_safety.use_vm_wr_mask = 1u;
            safety_apply(&in_snap, &sc, now, CONTROL_BASE_PERIOD_MS,
                         &g_ctl.shadow_safety, &smod);
            g_ctl.shadow_out = sc;
            g_ctl.shadow_valid = 1;
        } else {
            g_ctl.shadow_valid = 0;
        }
    }

    if (g_ctl.shadow_enabled) {
        g_ctl.state = TELEM_STATE_SHADOW;
    } else if (g_ctl.test_mode) {
        g_ctl.state = TELEM_STATE_TEST;
    } else {
        g_ctl.state = TELEM_STATE_RUN;
    }

    apply_outputs(now);
}

static void control_task(void *arg) {
    (void)arg;
    TickType_t wake = xTaskGetTickCount();
    for (;;) {
        const uint32_t now = board_uptime_ms();
        if (app_lock(200) == 0) {
            control_tick(now);
            app_unlock();
        }
        vTaskDelayUntil(&wake, pdMS_TO_TICKS(CONTROL_BASE_PERIOD_MS));
    }
}

void control_task_start(void) {
    memset(&g_ctl, 0, sizeof(g_ctl));
    g_state_mutex = xSemaphoreCreateMutex();
    configASSERT(g_state_mutex != 0);

    g_ctl.cur_out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    g_ctl.cur_out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    g_ctl.cur_out.alarm_level = 0;
    g_ctl.cur_out.param_id = PARAM_NONE;
    g_ctl.active_slot = APP_SLOT_NONE;
    g_ctl.period_ms = SAFETY_DEFAULT_PERIOD_MS;
    g_ctl.state = TELEM_STATE_BOOT;
    g_ctl.shadow_out = g_ctl.cur_out;
    safety_init_state(&g_ctl.safety);
    safety_init_state(&g_ctl.shadow_safety);
    s_next_vm_ms = 0u;

    /* Priority P3 (highest application task): Safety Kernel never starves. */
    configASSERT(xTaskCreate(control_task, "control", 256, 0, tskIDLE_PRIORITY + 3, 0) == pdPASS);
}
