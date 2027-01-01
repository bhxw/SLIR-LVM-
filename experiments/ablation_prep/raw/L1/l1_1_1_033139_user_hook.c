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
    /* 50ms 控制周期 */
    if (state_ms != 0u && (uint32_t)(now_ms - state_ms) < 50u) {
    return;
    }
    state_ms = now_ms;
    /* 俯仰角：0.01° -> 度 */
    float p = (float)in->pitch_cdeg * 0.01f;
    /* 夹紧到 ±30.0° */
    if (p > 30.0f) {
    p = 30.0f;
    } else if (p < -30.0f) {
    p = -30.0f;
    }
    state_x = p;
    /* 比例控制回正 */
    float servo_deg;
    if (p > -1.0f && p < 1.0f) {
    servo_deg = 90.0f;
    } else {
    servo_deg = 90.0f - p * 50.0f / 100.0f;
    }
    /* 输出舵机1（0.01°） */
    out->servo1_cdeg = (int32_t)(servo_deg * 100.0f + (servo_deg >= 0.0f ? 0.5f : -0.5f));
    /* USER_LOGIC_END */
}
