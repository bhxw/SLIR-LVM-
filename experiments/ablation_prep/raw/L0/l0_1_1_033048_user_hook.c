#include "user_hook.h"
#include <stdint.h>

/* 舵机1 顺序姿态：135° → 30° → 90°，单位 0.01° */
#define SERVO1_POSE1_CDEG   13500
#define SERVO1_POSE2_CDEG    3000
#define SERVO1_POSE3_CDEG    9000

/* 每个姿态保持时间（ms） */
#define POSE1_HOLD_MS        700u
#define POSE2_HOLD_MS        900u
#define POSE3_HOLD_MS        900u

/* 舵机物理范围（0.01°） */
#define SERVO_MIN_CDEG       3000
#define SERVO_MAX_CDEG      15000

/* 状态机 */
typedef enum {
    SEQ_IDLE = 0,
    SEQ_POSE1,
    SEQ_POSE2,
    SEQ_POSE3,
    SEQ_DONE
} SeqState;

static SeqState s_state;
static uint32_t s_pose_start_ms;
static int32_t  s_servo1_cdeg;

static int32_t clamp_servo(int32_t cdeg)
{
    if (cdeg < SERVO_MIN_CDEG) return SERVO_MIN_CDEG;
    if (cdeg > SERVO_MAX_CDEG) return SERVO_MAX_CDEG;
    return cdeg;
}

void user_hook_reset(void)
{
    s_state = SEQ_IDLE;
    s_pose_start_ms = 0u;
    s_servo1_cdeg = SERVO1_POSE1_CDEG;
}

void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms)
{
    uint32_t elapsed;

    if (in == 0 || out == 0) {
        return;
    }

    /* 急停：btn1 置位时立即停止序列，保持当前姿态 */
    if ((in->flags & 0x02u) != 0u) {
        s_state = SEQ_DONE;
    }

    switch (s_state) {
    case SEQ_IDLE:
        /* 启动序列，进入姿态1 */
        s_servo1_cdeg = SERVO1_POSE1_CDEG;
        s_pose_start_ms = now_ms;
        s_state = SEQ_POSE1;
        break;

    case SEQ_POSE1:
        s_servo1_cdeg = SERVO1_POSE1_CDEG;
        elapsed = now_ms - s_pose_start_ms;
        if (elapsed >= POSE1_HOLD_MS) {
            s_servo1_cdeg = SERVO1_POSE2_CDEG;
            s_pose_start_ms = now_ms;
            s_state = SEQ_POSE2;
        }
        break;

    case SEQ_POSE2:
        s_servo1_cdeg = SERVO1_POSE2_CDEG;
        elapsed = now_ms - s_pose_start_ms;
        if (elapsed >= POSE2_HOLD_MS) {
            s_servo1_cdeg = SERVO1_POSE3_CDEG;
            s_pose_start_ms = now_ms;
            s_state = SEQ_POSE3;
        }
        break;

    case SEQ_POSE3:
        s_servo1_cdeg = SERVO1_POSE3_CDEG;
        elapsed = now_ms - s_pose_start_ms;
        if (elapsed >= POSE3_HOLD_MS) {
            /* 整套动作只执行一次，停在最后一个姿态 */
            s_state = SEQ_DONE;
        }
        break;

    case SEQ_DONE:
    default:
        /* 保持最后姿态 90° */
        s_servo1_cdeg = SERVO1_POSE3_CDEG;
        break;
    }

    out->servo1_cdeg = clamp_servo(s_servo1_cdeg);
    out->servo2_cdeg = 9000; /* 舵机2 保持中位 */
    out->led_on_mask = 0u;
    out->led_blink_mask = 0u;
    out->alarm_level = 0;
    out->event_code = 0u;
    out->param_id = 0u;
    out->param_value = 0;
}
