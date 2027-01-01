#include "user_hook.h"
#include <stdint.h>

/* 急停按键：InputImage.flags bit1 */
#define FLAG_BTN1_ESTOP   (1u << 1)

/* 回执 LED 掩码 */
#define LED_ESTOP_ACK_MASK (1u << 8)   /* 掩码 8 */

/* 事件码 */
#define EVENT_TILT_WARN_SET 7u

/* 参数 id：1 = 倾斜告警阈值 */
#define PARAM_ID_TILT_WARN 1u

/* 目标阈值 40.0° -> 0.01° 单位 */
#define TILT_WARN_TARGET_CDEG 4000

/* 文件作用域状态 */
static uint8_t  s_estop_prev;      /* 上一拍急停按键状态，用于边沿检测 */
static uint8_t  s_threshold_set;   /* 阈值是否已下发（避免重复写参数） */

void user_hook_reset(void)
{
    s_estop_prev    = 0u;
    s_threshold_set = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint8_t estop_now;

    (void)now_ms; /* 本逻辑为电平/边沿驱动，无需额外计时 */

    if ((in == 0) || (out == 0)) {
        return;
    }

    /* 默认输出：本拍无事件、无参数写入、LED 全灭 */
    out->led_on_mask    = 0u;
    out->led_blink_mask = 0u;
    out->event_code     = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;

    estop_now = ((in->flags & FLAG_BTN1_ESTOP) != 0u) ? 1u : 0u;

    if (estop_now != 0u) {
        /* 急停按下：点亮掩码 8 的 LED 作为回执 */
        out->led_on_mask = LED_ESTOP_ACK_MASK;

        /* 仅在按下沿（或尚未下发时）写一次阈值参数，避免每拍重复下发 */
        if ((s_estop_prev == 0u) || (s_threshold_set == 0u)) {
            out->param_id    = PARAM_ID_TILT_WARN;
            out->param_value = TILT_WARN_TARGET_CDEG; /* 40.0° */
            out->event_code  = EVENT_TILT_WARN_SET;   /* 事件码 7 */
            s_threshold_set  = 1u;
        }
    } else {
        /* 按键松开：关闭回执 LED，并允许下次按下重新下发 */
        out->led_on_mask = 0u;
        s_threshold_set  = 0u;
    }

    s_estop_prev = estop_now;
}
