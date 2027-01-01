#include "user_hook.h"
#include <stdint.h>

/* 舵机斜坡扫描参数（单位：0.01°） */
#define SERVO_MIN_CDEG      3000
#define SERVO_MAX_CDEG      15000
#define SERVO_START_CDEG    9000    /* 90.0° 初始位置 */
#define SERVO_TARGET_CDEG   11000   /* 110.0° 目标上限 */
#define SERVO_STEP_CDEG     300     /* 每控制周期 +3.0° */

/* 控制周期 50 ms */
#define CONTROL_PERIOD_MS   50u

/* 文件作用域状态 */
static int32_t  s_servo1_cdeg;      /* 舵机1当前位置（0.01°） */
static uint32_t s_last_tick_ms;     /* 上次执行时刻 */
static uint8_t  s_initialized;      /* 是否已完成首拍初始化 */

void user_hook_reset(void)
{
    s_servo1_cdeg   = SERVO_START_CDEG;
    s_last_tick_ms  = 0u;
    s_initialized   = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    if ((in == 0) || (out == 0)) {
        return;
    }

    /* 首拍：记录时间基准，输出初始位置 */
    if (s_initialized == 0u) {
        s_initialized  = 1u;
        s_last_tick_ms = now_ms;
        s_servo1_cdeg  = SERVO_START_CDEG;
    } else {
        /* 非阻塞计时：仅在达到 50 ms 控制周期时推进斜坡 */
        uint32_t elapsed = now_ms - s_last_tick_ms;
        if (elapsed >= CONTROL_PERIOD_MS) {
            s_last_tick_ms = now_ms;

            if (s_servo1_cdeg < SERVO_TARGET_CDEG) {
                int32_t next = s_servo1_cdeg + SERVO_STEP_CDEG;
                if (next > SERVO_TARGET_CDEG) {
                    next = SERVO_TARGET_CDEG;
                }
                s_servo1_cdeg = next;
            }
            /* 到达或超过 110° 后保持不变 */
        }
    }

    /* 物理范围钳位，保证输出安全 */
    if (s_servo1_cdeg < SERVO_MIN_CDEG) {
        s_servo1_cdeg = SERVO_MIN_CDEG;
    } else if (s_servo1_cdeg > SERVO_MAX_CDEG) {
        s_servo1_cdeg = SERVO_MAX_CDEG;
    }

    /* 每拍把当前位置写给舵机1 */
    out->servo1_cdeg = s_servo1_cdeg;

    /* 其余输出字段保持安全默认值 */
    out->servo2_cdeg    = SERVO_START_CDEG;
    out->led_on_mask    = 0u;
    out->led_blink_mask = 0u;
    out->alarm_level    = 0;
    out->event_code     = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;
}
