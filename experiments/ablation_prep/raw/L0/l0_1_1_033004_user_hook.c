#include "user_hook.h"
#include <stdint.h>

/* 倾角保护联锁规则
 * - 俯仰角 > 20.0° (2000 cdeg) 连续保持 5 个控制周期 (5 * 50ms = 250ms)
 * - 触发后: 舵机1 = 50.0° (5000 cdeg), 告警等级 = 2, 告警灯常亮掩码 = 1
 * - 条件不满足: 舵机1 = 95.0° (9500 cdeg), 告警等级 = 0, 告警灯关闭
 */

#define PITCH_THRESHOLD_CDEG   2000   /* 20.0° */
#define PITCH_HOLD_CYCLES      5u     /* 连续 5 个控制周期 */
#define SERVO1_ALARM_CDEG      5000   /* 50.0° */
#define SERVO1_NORMAL_CDEG     9500   /* 95.0° */
#define ALARM_LEVEL_WARN       2
#define ALARM_LED_MASK         1u

static uint32_t s_hold_count;   /* 连续满足条件的周期计数 */
static uint8_t  s_latched;      /* 联锁是否已触发 */

void user_hook_reset(void)
{
    s_hold_count = 0u;
    s_latched = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    (void)now_ms;

    if (in == 0 || out == 0) {
        return;
    }

    /* 判断当前俯仰角是否超过阈值 */
    if (in->pitch_cdeg > PITCH_THRESHOLD_CDEG) {
        if (s_hold_count < PITCH_HOLD_CYCLES) {
            s_hold_count++;
        }
        if (s_hold_count >= PITCH_HOLD_CYCLES) {
            s_latched = 1u;
        }
    } else {
        s_hold_count = 0u;
        s_latched = 0u;
    }

    if (s_latched != 0u) {
        /* 联锁触发: 舵机1 转到 50°, 告警等级 2, 告警灯常亮掩码 1 */
        out->servo1_cdeg = SERVO1_ALARM_CDEG;
        out->alarm_level = ALARM_LEVEL_WARN;
        out->led_on_mask = ALARM_LED_MASK;
        out->led_blink_mask = 0u;
    } else {
        /* 条件不满足: 舵机1 回到 95°, 告警等级清零, 告警灯关闭 */
        out->servo1_cdeg = SERVO1_NORMAL_CDEG;
        out->alarm_level = 0;
        out->led_on_mask = 0u;
        out->led_blink_mask = 0u;
    }
}
