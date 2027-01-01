#include "user_hook.h"
#include <stdint.h>

/* 舵机角度常量，单位 0.01° */
#define SERVO1_MODE0_CDEG   4500   /* 45.00° */
#define SERVO1_MODE1_CDEG   12000  /* 120.00° */

/* 灯掩码常量 */
#define LED_MASK_MODE0      1u
#define LED_MASK_MODE1      4u

/* 模式数量 */
#define MODE_COUNT          2u

/* 文件作用域状态 */
static uint32_t s_mode;          /* 当前模式：0 或 1 */
static uint32_t s_prev_btn0;     /* 上一拍 btn0 电平，用于上升沿检测 */
static uint32_t s_initialized;   /* 是否已完成首拍初始化 */

void user_hook_reset(void)
{
    s_mode        = 0u;   /* 初始为模式 0 */
    s_prev_btn0   = 0u;
    s_initialized = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint32_t btn0;

    (void)now_ms; /* 本实现不需要额外计时，保留参数 */

    if ((in == 0) || (out == 0)) {
        return;
    }

    btn0 = (in->flags & 0x1u) ? 1u : 0u;

    /* 首拍：记录当前 btn0 电平，避免把上电时已按下的键误判为上升沿 */
    if (s_initialized == 0u) {
        s_prev_btn0   = btn0;
        s_initialized = 1u;
    } else {
        /* 上升沿：上一拍为 0，本拍为 1 */
        if ((s_prev_btn0 == 0u) && (btn0 == 1u)) {
            s_mode = (s_mode + 1u) % MODE_COUNT;
        }
        s_prev_btn0 = btn0;
    }

    /* 按当前模式输出 */
    if (s_mode == 0u) {
        out->servo1_cdeg = SERVO1_MODE0_CDEG;
        out->led_on_mask = LED_MASK_MODE0;
    } else {
        out->servo1_cdeg = SERVO1_MODE1_CDEG;
        out->led_on_mask = LED_MASK_MODE1;
    }

    /* 其余字段保持安全默认值 */
    out->servo2_cdeg    = 9000;  /* 中位 90.00° */
    out->led_blink_mask = 0u;
    out->alarm_level    = 0;
    out->event_code     = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;
}
