#include "user_hook.h"
#include <stdint.h>

/* 俯仰角阈值：10.0° = 1000 (0.01° 单位) */
#define PITCH_THRESHOLD_CDEG  1000
/* 本地 LED 掩码：bit2 */
#define LED_MASK_TILT         4u
/* 事件码：5 */
#define EVENT_TILT            5u

/* 状态：是否已触发（用于只发一次事件） */
static uint8_t s_tilt_active;

void user_hook_reset(void)
{
    s_tilt_active = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    (void)now_ms;

    if (in == 0 || out == 0) {
        return;
    }

    /* 默认输出：不改变舵机/告警，事件清零 */
    out->event_code = 0u;

    /* MPU 数据无效或过期时不做判断，保持当前状态 */
    if ((in->flags & (1u << 2)) == 0u || (in->flags & (1u << 3)) != 0u) {
        return;
    }

    if (in->pitch_cdeg > PITCH_THRESHOLD_CDEG) {
        /* 越过阈值：本地 LED 掩码设为 4 */
        out->led_on_mask = LED_MASK_TILT;
        out->led_blink_mask = 0u;

        /* 只发一次事件 5 */
        if (s_tilt_active == 0u) {
            s_tilt_active = 1u;
            out->event_code = EVENT_TILT;
        }
    } else {
        /* 回落：关灯，允许再次触发 */
        out->led_on_mask = 0u;
        out->led_blink_mask = 0u;
        s_tilt_active = 0u;
    }
}
