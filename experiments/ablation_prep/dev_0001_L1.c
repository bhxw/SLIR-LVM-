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
    /* 倾角保护联锁：俯仰角 > 20.0° 连续保持 5 个控制周期（50ms/拍） */
    {
    const int32_t pitch_limit_cdeg = 2000;   /* 20.0° */
    const uint32_t hold_ticks      = 5u;     /* 连续 5 拍 */
    /* state_x 用作连续超限计数（0..5），state_ms 记录首次超限时间戳 */
    if (in->pitch_cdeg > pitch_limit_cdeg) {
    if (state_x < (float)hold_ticks) {
    state_x += 1.0f;
    }
    if (state_x >= (float)hold_ticks) {
    /* 联锁动作：舵机1 -> 50.0°，告警等级 2，告警灯常亮掩码 1 */
    out->servo1_cdeg = 5000;
    out->alarm_level = 2;
    out->led_on_mask = 1u;
    out->led_blink_mask = 0u;
    out->event_code = 0x0001u;
    out->param_id = 1u;
    out->param_value = pitch_limit_cdeg;
    } else {
    /* 尚未满足连续保持，保持安全回位状态 */
    out->servo1_cdeg = 9500;
    out->alarm_level = 0;
    out->led_on_mask = 0u;
    out->led_blink_mask = 0u;
    }
    } else {
    /* 条件不满足：计数清零，舵机1 回 95.0°，告警清零，灯灭 */
    state_x = 0.0f;
    out->servo1_cdeg = 9500;
    out->alarm_level = 0;
    out->led_on_mask = 0u;
    out->led_blink_mask = 0u;
    }
    state_ms = now_ms;
    }
    /* USER_LOGIC_END */
}
