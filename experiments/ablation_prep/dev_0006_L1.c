/* TrustLogic L1 用户逻辑注入模板（框架固定，只有 USER_LOGIC 区间会被替换） */
#include <stdint.h>
#include "user_hook.h"

/* 框架提供的基础状态变量（LLM 片段可以直接读写） */
static float    state_x;      /* 通用状态量（初始 0.0f） */
static uint32_t state_ms;     /* 上次动作时间戳（ms） */

void user_hook_reset(void)
{
    state_x  = 0.0f;
    state_ms = 0u;
    /* USER_RESET_BEGIN */
    /* USER_RESET_END */
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    (void)in;
    (void)out;
    (void)now_ms;
    /* USER_LOGIC_BEGIN */
    /* 急停：bit1 置位即最高级告警，双舵机回中位 90°，全灯闪烁 */
    if ((in->flags & 0x2u) != 0u) {
    out->servo1_cdeg = 9000;
    out->servo2_cdeg = 9000;
    out->led_on_mask = 0u;
    out->led_blink_mask = 0xFFFFFFFFu;
    out->alarm_level = 3;
    out->event_code = 0xE001u;
    state_x = 1.0f;
    state_ms = now_ms;
    } else {
    /* 正常：保持工作角度 舵机1 120°、舵机2 50°，告警清零 */
    out->servo1_cdeg = 12000;
    out->servo2_cdeg = 5000;
    out->led_on_mask = 0u;
    out->led_blink_mask = 0u;
    out->alarm_level = 0;
    out->event_code = 0u;
    state_x = 0.0f;
    state_ms = now_ms;
    }
    /* USER_LOGIC_END */
}
