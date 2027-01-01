#include "user_hook.h"
#include <stdint.h>

/* 三档照明阈值（lux） */
#define LUX_LOW_THRESHOLD   80
#define LUX_HIGH_THRESHOLD  580

/* 输出掩码与告警等级 */
#define LED_MASK_LOW        5u   /* 低照度：LED 掩码 5 */
#define LED_MASK_MID        1u   /* 中照度：LED 掩码 1 */
#define LED_MASK_HIGH       0u   /* 高照度：LED 全灭 */

#define ALARM_LOW           2
#define ALARM_MID           0
#define ALARM_HIGH          0

/* 舵机中位（0.01°） */
#define SERVO_CENTER_CDEG   9000

/* 事件码：光照无效 */
#define EVENT_LUX_INVALID   1u

/* 文件作用域状态 */
static uint32_t s_last_tick_ms;
static uint32_t s_tick_count;
static int32_t  s_last_alarm_level;
static uint32_t s_last_led_mask;

void user_hook_reset(void)
{
    s_last_tick_ms     = 0u;
    s_tick_count       = 0u;
    s_last_alarm_level = 0;
    s_last_led_mask    = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    int32_t  lux;
    uint32_t led_mask;
    int32_t  alarm;
    uint32_t event_code;

    if ((in == 0) || (out == 0)) {
        return;
    }

    /* 非阻塞计时：记录本拍时间戳与计数（50 ms 周期由调度器保证） */
    s_last_tick_ms = now_ms;
    s_tick_count++;

    /* 舵机保持中位，不参与本需求 */
    out->servo1_cdeg = SERVO_CENTER_CDEG;
    out->servo2_cdeg = SERVO_CENTER_CDEG;

    /* 默认无闪烁、无参数写入 */
    out->led_blink_mask = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;

    event_code = 0u;

    /* 光照有效性检查：flags bit4 = lux_valid */
    if ((in->flags & (1u << 4)) == 0u) {
        /* 光照无效：保守处理为低照度告警，并上报事件 */
        led_mask   = LED_MASK_LOW;
        alarm      = ALARM_LOW;
        event_code = EVENT_LUX_INVALID;
    } else {
        lux = in->ext_lux;

        if (lux < LUX_LOW_THRESHOLD) {
            led_mask = LED_MASK_LOW;
            alarm    = ALARM_LOW;
        } else if (lux < LUX_HIGH_THRESHOLD) {
            led_mask = LED_MASK_MID;
            alarm    = ALARM_MID;
        } else {
            led_mask = LED_MASK_HIGH;
            alarm    = ALARM_HIGH;
        }
    }

    out->led_on_mask = led_mask;
    out->alarm_level = alarm;
    out->event_code  = event_code;

    /* 状态记录，便于后续扩展或诊断 */
    s_last_alarm_level = alarm;
    s_last_led_mask    = led_mask;
}
