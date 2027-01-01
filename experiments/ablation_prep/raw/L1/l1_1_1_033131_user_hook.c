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
    /* 三档照明控制，周期 50 ms */
    if ((in->flags & 0x10u) != 0u) {          /* lux_valid */
    int32_t lux = in->ext_lux;
    if (lux < 80) {
    out->led_on_mask = 5u;
    out->alarm_level = 2;
    } else if (lux < 580) {
    out->led_on_mask = 1u;
    out->alarm_level = 0;
    } else {
    out->led_on_mask = 0u;
    out->alarm_level = 0;
    }
    out->led_blink_mask = 0u;
    state_x = (float)lux;
    state_ms = now_ms;
    } else {
    /* 光照无效：保持安全默认（全灭、无告警） */
    out->led_on_mask = 0u;
    out->led_blink_mask = 0u;
    out->alarm_level = 0;
    }
    /* USER_LOGIC_END */
}
