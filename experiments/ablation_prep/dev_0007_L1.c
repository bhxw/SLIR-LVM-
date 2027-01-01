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
    /* 舵机1斜坡扫描：50ms 周期，每拍 +3°，上限 110°（11000 百分度） */
    if (state_ms == 0u) {
    state_ms = now_ms;          /* 首次运行：记录时间戳 */
    }
    if ((uint32_t)(now_ms - state_ms) >= 50u) {
    state_ms = now_ms;
    if (state_x < 11000.0f) {
    state_x += 300.0f;      /* +3° = +300 百分度 */
    if (state_x > 11000.0f) {
    state_x = 11000.0f;
    }
    }
    }
    out->servo1_cdeg = (int32_t)state_x;
    /* USER_LOGIC_END */
}
