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
    /* 俯仰角阈值 10.0° = 1000 (0.01° 单位) */
    if (in->pitch_cdeg > 1000) {
    if (state_x < 0.5f) {
    /* 首次越过阈值：发送事件 5，点亮 LED 掩码 4 */
    out->event_code = 5u;
    out->led_on_mask = 4u;
    state_x = 1.0f;
    state_ms = now_ms;
    }
    } else {
    /* 回落：关灯，允许再次触发 */
    if (state_x >= 0.5f) {
    out->led_on_mask = 0u;
    state_x = 0.0f;
    }
    }
    /* USER_LOGIC_END */
}
