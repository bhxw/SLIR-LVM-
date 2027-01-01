#include "user_hook.h"
#include <stdint.h>

/* 阈值定义（单位与 InputImage 一致） */
#define LUX_THRESHOLD        400     /* 光照阈值：低于 400 lux 触发 */
#define PITCH_THRESHOLD_CDEG 1500    /* 俯仰角阈值：15.0° = 1500 (0.01°) */

/* 输出常量 */
#define LED_MASK_ALARM       7u      /* 0b0111：告警时常亮掩码 */
#define LED_MASK_IDLE        2u      /* 0b0010：常态常亮掩码 */
#define ALARM_LEVEL_WARN     2       /* 警告等级 */
#define ALARM_LEVEL_NONE     0       /* 无告警 */

/* 输入 flags 位定义 */
#define FLAG_MPU_OK          (1u << 2)
#define FLAG_MPU_STALE       (1u << 3)
#define FLAG_LUX_VALID       (1u << 4)

/* 文件作用域状态 */
static uint32_t s_last_tick_ms;
static uint32_t s_initialized;

void user_hook_reset(void)
{
    s_last_tick_ms = 0u;
    s_initialized  = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint32_t lux_ok;
    uint32_t pitch_ok;
    uint32_t mpu_ok;
    uint32_t alarm_active;

    if ((in == 0) || (out == 0)) {
        return;
    }

    /* 非阻塞计时：记录本拍时间戳，不做忙等 */
    s_last_tick_ms = now_ms;
    s_initialized  = 1u;

    /* 数据有效性判断：光照有效且 MPU 正常且未过期 */
    lux_ok = ((in->flags & FLAG_LUX_VALID) != 0u) ? 1u : 0u;
    mpu_ok = (((in->flags & FLAG_MPU_OK) != 0u) &&
              ((in->flags & FLAG_MPU_STALE) == 0u)) ? 1u : 0u;

    /* 条件1：光照低于 400 lux */
    lux_ok = (lux_ok != 0u) && (in->ext_lux < LUX_THRESHOLD) ? 1u : 0u;

    /* 条件2：俯仰角大于 15.0°（严格大于） */
    pitch_ok = (mpu_ok != 0u) && (in->pitch_cdeg > PITCH_THRESHOLD_CDEG) ? 1u : 0u;

    /* 复合联动：两个条件同时满足才告警 */
    alarm_active = (lux_ok != 0u) && (pitch_ok != 0u) ? 1u : 0u;

    if (alarm_active != 0u) {
        out->led_on_mask = LED_MASK_ALARM;
        out->alarm_level = ALARM_LEVEL_WARN;
    } else {
        out->led_on_mask = LED_MASK_IDLE;
        out->alarm_level = ALARM_LEVEL_NONE;
    }

    /* 本逻辑不驱动闪烁、舵机与参数，保持安全默认值 */
    out->led_blink_mask = 0u;
    out->servo1_cdeg    = 9000;   /* 中位 */
    out->servo2_cdeg    = 9000;   /* 中位 */
    out->event_code     = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;
}
