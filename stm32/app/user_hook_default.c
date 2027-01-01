/* Default C user_hook: the "empty but safe" L0 baseline.
 * Overridden per experiment with link_user_hook.py --hook-c <file.c>.
 */
#include "user_hook.h"

void user_hook_reset(void) {
    /* no file-scope state in the default hook */
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms) {
    (void)in;
    (void)now_ms;
    out->servo1_cdeg = SAFETY_SERVO_HOME_CDEG;
    out->servo2_cdeg = SAFETY_SERVO_HOME_CDEG;
    out->led_on_mask = 0;
    out->led_blink_mask = 0;
    out->alarm_level = 0;
    out->event_code = 0;
    out->param_id = PARAM_NONE;
    out->param_value = 0;
}
