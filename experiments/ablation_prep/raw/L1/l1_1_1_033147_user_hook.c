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
    /* 急停按键（btn1，flags bit1）按下：调整倾角告警阈值并回执 */
    if ((in->flags & 0x02u) != 0u) {
    /* 仅在状态变化时执行一次参数下发与事件上报 */
    if (state_x < 0.5f) {
    out->param_id    = 1u;          /* 1 = 倾斜告警阈值 */
    out->param_value = 4000;        /* 40.0°（单位 0.01°） */
    out->event_code  = 7u;          /* 事件码 7 */
    state_x          = 1.0f;
    state_ms         = now_ms;
    }
    out->led_on_mask |= 0x08u;          /* 掩码 8 的 LED 常亮作为回执 */
    } else {
    /* 按键松开：关闭回执 LED，恢复待触发状态 */
    out->led_on_mask &= ~0x08u;
    state_x = 0.0f;
    }
    /* USER_LOGIC_END */
}
