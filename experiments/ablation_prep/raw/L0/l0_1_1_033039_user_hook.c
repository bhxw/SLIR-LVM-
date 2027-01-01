#include "user_hook.h"
#include <stdint.h>

/* 迟滞阈值（单位 0.01°） */
#define PITCH_ALARM_ON_CDEG   2400   /* 24.00° 触发 */
#define PITCH_ALARM_OFF_CDEG  1200   /* 12.00° 清除 */

/* 报警时点亮的 LED 掩码 */
#define ALARM_LED_MASK        0x01u

/* 文件作用域状态 */
static uint8_t s_alarm_active;   /* 0 = 未报警, 1 = 报警中 */

void user_hook_reset(void)
{
    s_alarm_active = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    int32_t pitch;

    (void)now_ms; /* 本逻辑无需计时，保留参数 */

    if ((in == 0) || (out == 0)) {
        return;
    }

    pitch = in->pitch_cdeg;

    /* 迟滞判断：高于上限触发，低于下限清除，中间保持 */
    if (pitch > PITCH_ALARM_ON_CDEG) {
        s_alarm_active = 1u;
    } else if (pitch < PITCH_ALARM_OFF_CDEG) {
        s_alarm_active = 0u;
    } else {
        /* 保持上一次状态 */
    }

    if (s_alarm_active != 0u) {
        out->alarm_level  = 1;
        out->led_on_mask  = ALARM_LED_MASK;
        out->led_blink_mask = 0u;
    } else {
        out->alarm_level  = 0;
        out->led_on_mask  = 0u;
        out->led_blink_mask = 0u;
    }
}
