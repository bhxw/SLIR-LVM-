#include "user_hook.h"
#include <stdint.h>

/* ---- 常量定义（单位：0.01°） ---- */
#define PITCH_CLAMP_CDEG     3000   /* ±30.0° 夹紧 */
#define PITCH_DEADBAND_CDEG  100    /* |p| < 1.0° 死区 */
#define SERVO_MID_CDEG       9000   /* 舵机中位 90.0° */
#define SERVO_MIN_CDEG       3000   /* 物理下限 30.0° */
#define SERVO_MAX_CDEG       15000  /* 物理上限 150.0° */
#define SERVO2_MID_CDEG      9000   /* 舵机2 保持中位 */

/* 比例系数：servo1 = 90° - p * 50/100
 * p 单位 0.01°，p*50/100 即 p/2（0.01° 单位下）。
 * 用整数运算：delta_cdeg = p_cdeg / 2，四舍五入处理符号。 */
static int32_t clamp_i32(int32_t v, int32_t lo, int32_t hi)
{
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

/* 文件作用域状态 */
static uint32_t s_last_tick_ms;
static uint8_t  s_inited;

void user_hook_reset(void)
{
    s_last_tick_ms = 0u;
    s_inited = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    int32_t p_cdeg;
    int32_t servo1;

    if (in == 0 || out == 0) {
        return;
    }

    /* 非阻塞节拍控制：50 ms 周期，未到周期则保持上次输出 */
    if (s_inited != 0u) {
        uint32_t elapsed = now_ms - s_last_tick_ms;
        if (elapsed < 50u) {
            return;
        }
    }
    s_last_tick_ms = now_ms;
    s_inited = 1u;

    /* 1) 取俯仰角并夹紧到 ±30.0° */
    p_cdeg = clamp_i32(in->pitch_cdeg, -PITCH_CLAMP_CDEG, PITCH_CLAMP_CDEG);

    /* 2) 死区判断：|p| < 1.0° 时舵机1 回中位 90° */
    if (p_cdeg > -PITCH_DEADBAND_CDEG && p_cdeg < PITCH_DEADBAND_CDEG) {
        servo1 = SERVO_MID_CDEG;
    } else {
        /* servo1 = 90° - p * 50/100，即 9000 - p/2（0.01° 单位） */
        int32_t delta = p_cdeg / 2; /* 截断向零，误差 ≤ 0.005°，可接受 */
        servo1 = SERVO_MID_CDEG - delta;
    }

    /* 3) 物理范围限幅 */
    servo1 = clamp_i32(servo1, SERVO_MIN_CDEG, SERVO_MAX_CDEG);

    /* 4) 输出 */
    out->servo1_cdeg = servo1;
    out->servo2_cdeg = SERVO2_MID_CDEG;

    /* 5) 告警与事件：MPU 数据失效时上报 */
    if ((in->flags & (1u << 2)) == 0u || (in->flags & (1u << 3)) != 0u) {
        out->alarm_level = 2;
        out->event_code  = 0x0001u; /* MPU 无效/过期 */
    } else {
        out->alarm_level = 0;
        out->event_code  = 0u;
    }

    /* LED：正常时 LED0 常亮，告警时 LED1 闪烁 */
    if (out->alarm_level > 0) {
        out->led_on_mask    = 0u;
        out->led_blink_mask = (1u << 1);
    } else {
        out->led_on_mask    = (1u << 0);
        out->led_blink_mask = 0u;
    }

    /* 参数回传：倾斜告警阈值（此处固定为 30.0°） */
    out->param_id    = 1u;
    out->param_value = PITCH_CLAMP_CDEG;
}
