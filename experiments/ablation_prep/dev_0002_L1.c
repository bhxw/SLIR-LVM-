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
    /* 迟滞过倾报警：pitch > 24.00° 触发，pitch < 12.00° 清除，中间保持 */
    if (in->pitch_cdeg > 2400) {
    state_x = 1.0f;                 /* 进入报警态 */
    } else if (in->pitch_cdeg < 1200) {
    state_x = 0.0f;                 /* 清除报警态 */
    } else {
    /* 12.00° ~ 24.00° 之间维持上一次状态 */
    }
    if (state_x > 0.5f) {
    out->alarm_level = 1;
    out->led_on_mask |= 0x1u;       /* 点亮掩码 1 的灯 */
    } else {
    out->alarm_level = 0;
    out->led_on_mask &= ~0x1u;      /* 熄灭掩码 1 的灯 */
    }
    /* USER_LOGIC_END */
}
