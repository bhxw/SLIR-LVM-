#include "user_hook.h"
#include <stdint.h>

/* 角度单位 0.01° */
#define SERVO_MIN_CDEG      3000
#define SERVO_MAX_CDEG      15000
#define SERVO_CENTER_CDEG   9000

/* 正常工作角度 */
#define SERVO1_WORK_CDEG    12000   /* 120.00° */
#define SERVO2_WORK_CDEG    5000    /*  50.00° */

/* 告警等级 */
#define ALARM_NONE          0
#define ALARM_ESTOP         3

/* 事件码 */
#define EVENT_NONE          0u
#define EVENT_ESTOP         1u

/* 输入标志位 */
#define FLAG_BTN1_ESTOP     (1u << 1)

/* 全灯掩码（按需调整位宽，这里使用低 8 位） */
#define LED_ALL_MASK        0x000000FFu

/* 文件作用域状态 */
static uint32_t s_last_tick_ms;
static uint32_t s_estop_latched;
static uint32_t s_blink_phase;

static int32_t clamp_servo(int32_t cdeg)
{
    if (cdeg < SERVO_MIN_CDEG) {
        return SERVO_MIN_CDEG;
    }
    if (cdeg > SERVO_MAX_CDEG) {
        return SERVO_MAX_CDEG;
    }
    return cdeg;
}

void user_hook_reset(void)
{
    s_last_tick_ms  = 0u;
    s_estop_latched = 0u;
    s_blink_phase   = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint32_t estop_pressed;
    uint32_t elapsed_ms;

    if ((in == 0) || (out == 0)) {
        return;
    }

    /* 非阻塞计时：用 tick_ms 计算经过时间，驱动闪烁相位 */
    elapsed_ms = (uint32_t)(in->tick_ms - s_last_tick_ms);
    s_last_tick_ms = in->tick_ms;
    if (elapsed_ms >= 50u) {
        s_blink_phase ^= 1u;
    }

    estop_pressed = ((in->flags & FLAG_BTN1_ESTOP) != 0u) ? 1u : 0u;

    /* 急停锁存：按下即进入最高级告警，松开后本拍仍保持，直到下一拍正常判定 */
    if (estop_pressed != 0u) {
        s_estop_latched = 1u;
    }

    if (s_estop_latched != 0u) {
        /* 急停：双舵机立刻回中位，最高级告警，全灯闪烁 */
        out->servo1_cdeg    = SERVO_CENTER_CDEG;
        out->servo2_cdeg    = SERVO_CENTER_CDEG;
        out->led_on_mask    = 0u;
        out->led_blink_mask = LED_ALL_MASK;
        out->alarm_level    = ALARM_ESTOP;
        out->event_code     = EVENT_ESTOP;
        out->param_id       = 0u;
        out->param_value    = 0;

        /* 急停松开后清除锁存，下一拍恢复正常 */
        if (estop_pressed == 0u) {
            s_estop_latched = 0u;
        }
    } else {
        /* 正常：保持工作角度，告警清零，灯常亮 */
        out->servo1_cdeg    = clamp_servo(SERVO1_WORK_CDEG);
        out->servo2_cdeg    = clamp_servo(SERVO2_WORK_CDEG);
        out->led_on_mask    = LED_ALL_MASK;
        out->led_blink_mask = 0u;
        out->alarm_level    = ALARM_NONE;
        out->event_code     = EVENT_NONE;
        out->param_id       = 0u;
        out->param_value    = 0;
    }
}
