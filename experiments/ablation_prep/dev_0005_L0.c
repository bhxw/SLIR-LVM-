#include "user_hook.h"
#include <stdint.h>

/* 舵机1巡检参数（单位 0.01°） */
#define SERVO1_ANGLE_A_CDEG   3000   /* 30.00° */
#define SERVO1_ANGLE_B_CDEG   13500  /* 135.00° */
#define SERVO1_HOLD_MS        700u   /* 每段保持 700 ms */
#define SERVO1_CYCLES         2u     /* 重复二轮 */

/* 状态机阶段 */
typedef enum {
    PHASE_HOLD_A = 0,
    PHASE_HOLD_B = 1
} Servo1Phase;

static Servo1Phase s_phase;
static uint32_t    s_phase_start_ms;
static uint32_t    s_cycle_count;   /* 已完成 (A+B) 的轮数 */
static int32_t     s_servo1_cdeg;
static uint8_t     s_initialized;

void user_hook_reset(void)
{
    s_phase          = PHASE_HOLD_A;
    s_phase_start_ms = 0u;
    s_cycle_count    = 0u;
    s_servo1_cdeg    = SERVO1_ANGLE_A_CDEG;
    s_initialized    = 0u;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint32_t elapsed;

    if (in == 0 || out == 0) {
        return;
    }

    /* 首次运行：以当前时刻为起点，输出 A 角 */
    if (s_initialized == 0u) {
        s_initialized    = 1u;
        s_phase          = PHASE_HOLD_A;
        s_phase_start_ms = now_ms;
        s_cycle_count    = 0u;
        s_servo1_cdeg    = SERVO1_ANGLE_A_CDEG;
    }

    /* 非阻塞计时：计算当前阶段已保持时间 */
    elapsed = now_ms - s_phase_start_ms;

    if (elapsed >= SERVO1_HOLD_MS) {
        /* 推进到下一阶段，起点对齐到 now_ms，避免累积漂移 */
        s_phase_start_ms = now_ms;

        if (s_phase == PHASE_HOLD_A) {
            s_phase       = PHASE_HOLD_B;
            s_servo1_cdeg = SERVO1_ANGLE_B_CDEG;
        } else {
            /* 完成一轮 A+B */
            s_cycle_count++;
            if (s_cycle_count >= SERVO1_CYCLES) {
                s_cycle_count = 0u;   /* 二轮结束，重新开始循环 */
            }
            s_phase       = PHASE_HOLD_A;
            s_servo1_cdeg = SERVO1_ANGLE_A_CDEG;
        }
    }

    /* 输出：舵机1 巡检角度，舵机2 保持中位 */
    out->servo1_cdeg = s_servo1_cdeg;
    out->servo2_cdeg = 9000;

    /* 其余字段保持安全默认值 */
    out->led_on_mask    = 0u;
    out->led_blink_mask = 0u;
    out->alarm_level    = 0;
    out->event_code     = 0u;
    out->param_id       = 0u;
    out->param_value    = 0;
}
