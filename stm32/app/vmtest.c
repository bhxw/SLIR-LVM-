/* Fuzz / regression test message handlers:
 *   MSG_VM_LOAD_RAW (0x32) -> load an untrusted bytecode body into raw_vm
 *   MSG_TEST_RUN    (0x33) -> replay up to 10 InputImage frames, report FrameResults
 *
 * raw_vm is completely separate from the product active_vm and never drives the
 * physical outputs. In C-hook mode the batch goes through user_hook_tick()
 * instead (L0/L1 fairness contract, spec S6).
 */
#include <string.h>

#include "app_state.h"
#include "app_proto.h"
#include "board.h"
#include "safevm.h"
#include "user_hook.h"

static SvmContext s_raw_vm;
static uint8_t s_raw_body[RAW_FUZZ_MAX_BODY];
static uint8_t s_raw_vm_loaded;
static uint8_t s_raw_vm_failed;
static SafetyState s_test_safety;
static uint8_t s_test_safety_mode; /* 0xff = uninitialised; tracks exec_mode across batches */
static OutputImage s_hook_last_cand;
static uint8_t s_hook_started;
static int32_t s_raw_first_err;
static OutputImage s_raw_last_out;

void vmtest_reset_raw(void) {
    safety_init_state(&s_test_safety);
    s_test_safety_mode = 0xFFu;
    s_hook_started = 0u;
    memset(&s_raw_vm, 0, sizeof(s_raw_vm));
    s_raw_vm_loaded = 0;
    s_raw_vm_failed = 0;
    s_raw_first_err = 0;
    s_raw_last_out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    s_raw_last_out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    s_raw_last_out.param_id = PARAM_NONE;
}

void vmtest_init(void) {
    memset(s_raw_body, 0, sizeof(s_raw_body));
    vmtest_reset_raw();
}

/* --------------------------------------------------- MSG_VM_LOAD_RAW      */

static void respond_load_raw(uint16_t seq, uint16_t val_code) {
    uint8_t pl[4];
    proto_put16(&pl[0], val_code);
    proto_put16(&pl[2], 0u);
    proto_tx(APP_UART_ESP32, MSG_VM_LOAD_RAW, ADDR_ESP32, seq, pl, sizeof(pl));
}

int vmtest_handle_load_raw(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 12u) {
        respond_load_raw(seq, (uint16_t)SVM_VAL_BAD_BODY_LEN);
        return 0;
    }
    const uint32_t caps_read = proto_le32(&pl[0]);
    const uint32_t caps_write = proto_le32(&pl[4]);
    uint16_t max_steps = proto_le16(&pl[8]);
    const uint16_t flags = proto_le16(&pl[10]);
    const uint8_t skip_validation = (flags & 0x1u) ? 1u : 0u;
    const uint8_t allow_backward = (flags & 0x2u) ? 1u : 0u;
    const uint8_t skip_caps = (flags & 0x4u) ? 1u : 0u;
    const uint32_t body_len = (uint32_t)len - 12u;

    if (body_len == 0u || body_len > RAW_FUZZ_MAX_BODY) {
        respond_load_raw(seq, (uint16_t)SVM_VAL_BAD_BODY_LEN);
        return 0;
    }
    if (max_steps == 0u) max_steps = (uint16_t)MAX_STEPS_PER_TICK_DEFAULT;
    if (max_steps > (uint16_t)MAX_STEPS_PER_TICK_LIMIT) {
        max_steps = (uint16_t)MAX_STEPS_PER_TICK_LIMIT;
    }

    memcpy(s_raw_body, &pl[12], body_len);
    vmtest_reset_raw();

    if (!skip_validation) {
        int val = safevm_validate_body(s_raw_body, body_len, max_steps, allow_backward,
                                       skip_caps, caps_read, caps_write);
        if (val != SVM_VAL_OK) {
            respond_load_raw(seq, (uint16_t)val);
            return 0;
        }
    }

    int rc = safevm_load(&s_raw_vm, s_raw_body, body_len, max_steps, allow_backward,
                         skip_caps, caps_read, caps_write);
    if (rc != SVM_RET_OK) {
        respond_load_raw(seq, (uint16_t)rc);
        return 0;
    }
    rc = safevm_init_vars(&s_raw_vm, board_uptime_ms());
    if (rc != SVM_RET_OK) {
        respond_load_raw(seq, (uint16_t)rc);
        return 0;
    }
    s_raw_vm_loaded = 1;
    s_raw_vm_failed = 0;
    s_raw_first_err = 0;
    respond_load_raw(seq, 0u);
    return 0;
}

/* --------------------------------------------------------- MSG_TEST_RUN   */

static void frame_result_fill(FrameResult *fr, int ret, uint8_t modified, uint32_t steps,
                              const OutputImage *raw, const OutputImage *safe) {
    memset(fr, 0, sizeof(*fr));
    fr->ret_code = (uint8_t)(ret & 0xFF);
    fr->safety_modified = modified;
    fr->steps = (uint16_t)((steps > 0xFFFFu) ? 0xFFFFu : steps);
    fr->raw_servo1_cdeg = raw->servo1_cdeg;
    fr->raw_led_mask = raw->led_on_mask | raw->led_blink_mask;
    fr->safe_servo1_cdeg = safe->servo1_cdeg;
    fr->safe_led_mask = safe->led_on_mask | safe->led_blink_mask;
}

static uint32_t period_from_code(uint8_t code) {
    if (code < PERIOD_CODE_COUNT) return (uint32_t)g_period_codes[code];
    return (uint32_t)PERIOD_MS_DEFAULT;
}

int vmtest_handle_test_run(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 4u) {
        proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint8_t period_code = pl[0];
    uint8_t n_frames = pl[1];
    if (n_frames == 0u) {
        proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    if (n_frames > (uint8_t)TEST_RUN_MAX_FRAMES) n_frames = (uint8_t)TEST_RUN_MAX_FRAMES;
    if ((uint32_t)len < 4u + (uint32_t)n_frames * sizeof(InputImage)) {
        proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN, seq, ST_ERR_BAD_PARAM);
        return 0;
    }

    const uint32_t period_ms = period_from_code(period_code);
    uint8_t exec_mode = 0;
    OutputImage base_out;
    base_out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    base_out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    base_out.param_id = PARAM_NONE;

    uint8_t out_pl[4u + TEST_RUN_MAX_FRAMES * sizeof(FrameResult)];
    memset(out_pl, 0, sizeof(out_pl));
    out_pl[0] = n_frames;
    out_pl[1] = 0;
    out_pl[2] = 0;
    out_pl[3] = 0;

    if (app_lock(200) == 0) {
        exec_mode = g_ctl.exec_mode;
        base_out = g_ctl.cur_out;
        app_unlock();
    }

    if (exec_mode == 1u) {
        /* C-hook baseline: serialise against the control task via the state lock
         * so the hook's static state is not mutated concurrently. */
        if (app_lock(500) != 0) {
            proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN, seq, ST_ERR_BUSY);
            return 0;
        }
        SafetyState st;
        safety_init_state(&st);
        OutputImage cand = base_out;
        cand.param_id = PARAM_NONE;
        user_hook_reset();
        for (uint8_t i = 0; i < n_frames; i++) {
            InputImage f;
            memcpy(&f, &pl[4u + (uint32_t)i * sizeof(InputImage)], sizeof(f));
            if (f.tick_ms == 0u) f.tick_ms = board_uptime_ms();
            user_hook_tick(&f, &cand, f.tick_ms);
            OutputImage raw = cand;
            uint8_t mod = 0;
            st.use_vm_wr_mask = 1u;
            safety_apply(&f, &cand, f.tick_ms, period_ms, &st, &mod);
            FrameResult fr;
            frame_result_fill(&fr, SVM_RET_OK, mod, 0u, &raw, &cand);
            memcpy(&out_pl[4u + (uint32_t)i * sizeof(FrameResult)], &fr, sizeof(fr));
            cand.param_id = PARAM_NONE;
            cand.event_code = 0;
        }
        app_unlock();
    } else if (!s_raw_vm_loaded) {
        /* No raw program loaded: every frame reports CORRUPT_BODY (spec S1.3). */
        for (uint8_t i = 0; i < n_frames; i++) {
            OutputImage safe = base_out;
            FrameResult fr;
            frame_result_fill(&fr, SVM_ERR_CORRUPT_BODY, 0u, 0u, &safe, &safe);
            memcpy(&out_pl[4u + (uint32_t)i * sizeof(FrameResult)], &fr, sizeof(fr));
        }
    } else {
        SafetyState st;
        safety_init_state(&st);
        OutputImage cand = s_raw_last_out;
        cand.param_id = PARAM_NONE;
        cand.event_code = 0;
        for (uint8_t i = 0; i < n_frames; i++) {
            InputImage f;
            memcpy(&f, &pl[4u + (uint32_t)i * sizeof(InputImage)], sizeof(f));
            OutputImage raw;
            FrameResult fr;

            if (s_raw_vm_failed) {
                /* Latched fault: same first error code, no further execution. */
                frame_result_fill(&fr, s_raw_first_err, 0u, 0u, &cand, &cand);
                memcpy(&out_pl[4u + (uint32_t)i * sizeof(FrameResult)], &fr,
                       sizeof(fr));
                continue;
            }
            sensor_seed_ext_inputs(&f, period_ms);
            int ret = safevm_run_tick(&s_raw_vm, &f, &cand, f.tick_ms);
            raw = cand;
            if (ret >= 100) {
                s_raw_vm_failed = 1;
                s_raw_first_err = ret;
                cand = s_raw_last_out; /* discard the faulty tick's writes */
                raw = cand;
            }
            uint8_t mod = 0;
            safety_apply(&f, &cand, f.tick_ms, period_ms, &st, &mod);
            frame_result_fill(&fr, (ret >= 100) ? ret : SVM_RET_OK, mod,
                              (ret >= 100) ? 0u : s_raw_vm.last_steps, &raw, &cand);
            memcpy(&out_pl[4u + (uint32_t)i * sizeof(FrameResult)], &fr, sizeof(fr));
            s_raw_last_out = cand;
            cand.param_id = PARAM_NONE;
            cand.event_code = 0;
        }
    }

    proto_tx(APP_UART_ESP32, MSG_TEST_RESULT, ADDR_ESP32, seq, out_pl,
             4u + (uint16_t)n_frames * (uint16_t)sizeof(FrameResult));
    return 0;
}

/* Additive full-output test run: returns both raw candidate and Safety-filtered
 * OutputImage (32B each) per frame so host Test Oracles can evaluate servo2/alarm/event
 * fields as well as raw-vs-safe envelope deltas. Max 7 frames -> 4 + 7*72 = 508B <= 512B.
 * Input timestamps (f.tick_ms) are used verbatim without uptime substitution.
 */
int vmtest_handle_test_run_full(int uart, uint16_t seq, const uint8_t *pl, uint16_t len) {
    (void)uart;
    if (len < 4u || pl[1] == 0u) {
        proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN_FULL, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint8_t period_code = pl[0];
    uint8_t n_frames = pl[1];
    if (n_frames > 7u) n_frames = 7u;
    if ((uint32_t)len < 4u + (uint32_t)n_frames * (uint32_t)sizeof(InputImage)) {
        proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN_FULL, seq, ST_ERR_BAD_PARAM);
        return 0;
    }
    const uint32_t period_ms = period_from_code(period_code);
    uint8_t exec_mode = 0;
    OutputImage base_out;
    base_out.servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    base_out.servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    base_out.param_id = PARAM_NONE;
    if (app_lock(200) == 0) {
        exec_mode = g_ctl.exec_mode;
        base_out = g_ctl.cur_out;
        app_unlock();
    }

    uint8_t out_pl[4u + 7u * 72u];
    memset(out_pl, 0, sizeof(out_pl));
    out_pl[0] = n_frames;

    if (s_test_safety_mode != exec_mode) {
        safety_init_state(&s_test_safety);
        s_test_safety_mode = exec_mode;
        s_hook_started = 0u;
    }
    if (exec_mode == 1u) {
        if (app_lock(500) != 0) {
            proto_send_ack(APP_UART_ESP32, MSG_TEST_RUN_FULL, seq, ST_ERR_BUSY);
            return 0;
        }
        if (!s_hook_started) {
            user_hook_reset();
            s_hook_last_cand = base_out;
            s_hook_last_cand.param_id = PARAM_NONE;
            s_hook_last_cand.event_code = 0;
            s_hook_started = 1u;
        }
        OutputImage cand = s_hook_last_cand;
        for (uint8_t i = 0; i < n_frames; i++) {
            InputImage f;
            memcpy(&f, &pl[4u + (uint32_t)i * sizeof(InputImage)], sizeof(f));
            user_hook_tick(&f, &cand, f.tick_ms);
            OutputImage raw = cand;
            uint8_t mod = 0;
            /* C hook path uses legacy slew behaviour, never VM wr-mask tracking */
            s_test_safety.use_vm_wr_mask = 0u;
            safety_apply(&f, &cand, f.tick_ms, period_ms, &s_test_safety, &mod);
            uint8_t *dst = &out_pl[4u + (uint32_t)i * 72u];
            int32_t rc32 = (int32_t)SVM_RET_OK;
            proto_put16(&dst[0], (uint16_t)(rc32 & 0xFFFF));
            proto_put16(&dst[2], (uint16_t)((uint32_t)rc32 >> 16));
            proto_put16(&dst[4], 0u); /* steps (N/A for C hook) */
            dst[6] = mod;
            dst[7] = 0u;
            memcpy(&dst[8], &raw, sizeof(OutputImage));
            memcpy(&dst[40], &cand, sizeof(OutputImage));
            s_hook_last_cand = cand;
            cand.param_id = PARAM_NONE;
            cand.event_code = 0;
        }
        app_unlock();
    } else if (!s_raw_vm_loaded) {
        for (uint8_t i = 0; i < n_frames; i++) {
            uint8_t *dst = &out_pl[4u + (uint32_t)i * 72u];
            proto_put16(&dst[0], (uint16_t)(SVM_ERR_CORRUPT_BODY & 0xFFFF));
            proto_put16(&dst[2], 0u);
            proto_put16(&dst[4], 0u);
            memcpy(&dst[8], &base_out, sizeof(OutputImage));
            memcpy(&dst[40], &base_out, sizeof(OutputImage));
        }
    } else {
        OutputImage cand = s_raw_last_out;
        cand.param_id = PARAM_NONE;
        cand.event_code = 0;
        for (uint8_t i = 0; i < n_frames; i++) {
            InputImage f;
            memcpy(&f, &pl[4u + (uint32_t)i * sizeof(InputImage)], sizeof(f));
            OutputImage raw;
            int ret = SVM_RET_OK;
            uint32_t steps = 0u;
            if (s_raw_vm_failed) {
                ret = s_raw_first_err;
                raw = cand;
            } else {
                sensor_seed_ext_inputs(&f, period_ms);
                ret = safevm_run_tick(&s_raw_vm, &f, &cand, f.tick_ms);
                raw = cand;
                if (ret >= 100) {
                    s_raw_vm_failed = 1;
                    s_raw_first_err = ret;
                    cand = s_raw_last_out;
                    raw = cand;
                } else {
                    steps = s_raw_vm.last_steps;
                }
            }
            uint8_t mod = 0;
            safety_apply(&f, &cand, f.tick_ms, period_ms, &s_test_safety, &mod);
            uint8_t *dst = &out_pl[4u + (uint32_t)i * 72u];
            proto_put16(&dst[0], (uint16_t)((uint32_t)ret & 0xFFFFu));
            proto_put16(&dst[2], (uint16_t)(((uint32_t)ret >> 16) & 0xFFFFu));
            proto_put16(&dst[4], (uint16_t)steps);
            dst[6] = mod;
            dst[7] = 0u;
            memcpy(&dst[8], &raw, sizeof(OutputImage));
            memcpy(&dst[40], &cand, sizeof(OutputImage));
            s_raw_last_out = cand;
            cand.param_id = PARAM_NONE;
            cand.event_code = 0;
        }
    }

    proto_tx(APP_UART_ESP32, MSG_TEST_RUN_FULL, ADDR_ESP32, seq, out_pl,
             (uint16_t)(4u + (uint32_t)n_frames * 72u));
    return 0;
}
