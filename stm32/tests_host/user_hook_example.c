/* Example L0 "free C" user_hook used to measure the fast relink path.
 * It is NOT part of the default firmware build; link it with:
 *   python stm32/link_user_hook.py --hook-c stm32/tests_host/user_hook_example.c \
 *          --out-bin stm32/build_A/out_l0.bin --node 1
 *
 * Behaviour: keep servo1 at 90 deg, mirror the native tilt warning parameter
 * supplied by the main program (LED1 blink when |pitch| > 20 deg).
 */
#include "user_hook.h"

#define TILT_WARN_CDEG 2000 /* 20.00 deg */

static int32_t s_counter;

void user_hook_reset(void) { s_counter = 0; }

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {
    (void)now_ms;
    s_counter++;

    out->servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    out->servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    out->led_on_mask = 0;
    out->led_blink_mask = 0;
    out->alarm_level = 0;
    out->event_code = 0;
    out->param_id = PARAM_NONE;
    out->param_value = 0;

    if (in->pitch_cdeg > TILT_WARN_CDEG || in->pitch_cdeg < -TILT_WARN_CDEG) {
        out->led_blink_mask = 0x01;
        out->alarm_level = 1;
    }
    if ((in->flags & IN_FLAG_BTN1) != 0u) {
        out->servo1_cdeg = SAFETY_SERVO_MIN_CDEG;
        out->alarm_level = 3;
    }
}
