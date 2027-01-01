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
    /* 舵机1节拍巡检：30°保持700ms → 135°保持700ms，循环往复 */
    {
    const int32_t  angle_a_cdeg = 3000;   /* 30.00° */
    const int32_t  angle_b_cdeg = 13500;  /* 135.00° */
    const uint32_t hold_ms      = 700u;
    /* state_x 编码：0 = 阶段A(30°)，1 = 阶段B(135°) */
    if (state_ms == 0u) {
    state_x  = 0.0f;
    state_ms = now_ms;
    }
    if ((uint32_t)(now_ms - state_ms) >= hold_ms) {
    state_ms = now_ms;
    state_x  = (state_x < 0.5f) ? 1.0f : 0.0f;
    }
    out->servo1_cdeg = (state_x < 0.5f) ? angle_a_cdeg : angle_b_cdeg;
    }
    /* USER_LOGIC_END */
}
