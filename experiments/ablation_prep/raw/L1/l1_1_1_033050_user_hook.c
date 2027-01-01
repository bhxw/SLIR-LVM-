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
    /* 舵机1 三姿态顺序动作：135° → 30° → 90°，各保持 700/900/900 ms，仅执行一次 */
    {
    const int32_t pose_cdeg[3] = { 13500, 3000, 9000 };
    const uint32_t hold_ms[3]  = { 700u, 900u, 900u };
    uint32_t idx;
    uint32_t elapsed;
    if (state_x < 0.0f) {
    state_x = 0.0f;
    }
    idx = (uint32_t)state_x;
    if (idx > 2u) {
    idx = 2u;
    }
    if (state_ms == 0u) {
    state_ms = now_ms;
    }
    elapsed = now_ms - state_ms;
    if (idx < 2u && elapsed >= hold_ms[idx]) {
    idx++;
    state_ms = now_ms;
    elapsed = 0u;
    }
    state_x = (float)idx;
    out->servo1_cdeg = pose_cdeg[idx];
    }
    /* USER_LOGIC_END */
}
