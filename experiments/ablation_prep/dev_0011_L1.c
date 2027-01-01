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
    /* 双模式切换：btn0 上升沿翻转模式，模式0=45°/灯1，模式1=120°/灯4 */
    {
    static uint8_t mode = 0u;      /* 当前模式 0/1 */
    static uint8_t btn_prev = 0u;  /* 上一拍 btn0 电平 */
    uint8_t btn_now = (uint8_t)((in->flags & 0x1u) ? 1u : 0u);
    if (btn_now && !btn_prev) {
    mode = (uint8_t)(mode ^ 1u);
    }
    btn_prev = btn_now;
    if (mode == 0u) {
    out->servo1_cdeg = 4500;   /* 45.00° */
    out->led_on_mask = 0x1u;
    } else {
    out->servo1_cdeg = 12000;  /* 120.00° */
    out->led_on_mask = 0x4u;
    }
    }
    /* USER_LOGIC_END */
}
