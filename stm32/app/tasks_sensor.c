/* Sensor task: reads MPU6050 over I2C1 and publishes double-buffered InputImage.
 *
 * Node A reads the real MPU6050 over I2C1 at 100 kHz and forwards every input
 * snapshot to node B over USART3 (MSG_PEER_INPUT). Node B has no IMU: it mirrors
 * the snapshot received from A (stale after PEER_STALE_MS) so both nodes run the
 * exact same control pipeline on the same physical stimulus.
 */
#include <math.h>
#include <string.h>

#include "app_state.h"
#include "board.h"

sensor_state_t g_sensor;

#define MPU_ACC_LSB_PER_G 16384.0f
#define MPU_GYRO_LSB_PER_DPS 131.0f
#define MPU_RAD_TO_DEG 57.2957795f
#define MPU_FILTER_LEN 4u

/* ------------------------------------------------- SLIR 2.0 integer support */

/* Floor integer square root (Newton-free binary search).  Inputs are bounded by
 * the MPU6050 ranges (|axis| <= ~2000 mg, |gyro| <= 2500 dps10) but the helper
 * is generic for u32 <= 0xFFFFFFFF as long as the root fits in 16 bits, which
 * holds here (sqrt(3 * 32768^2) < 65536).  Pure integer: no libm/flash bloat. */
static uint32_t isqrt_u32(uint32_t v) {
    uint32_t lo = 0u;
    uint32_t hi = 65535u;
    uint32_t best = 0u;
    while (lo <= hi) {
        uint32_t mid = (lo + hi) >> 1;
        uint32_t sq = mid * mid; /* <= 65535^2 < 2^32: no overflow */
        if (sq == v) {
            return mid;
        }
        if (sq < v) {
            best = mid;
            lo = mid + 1u;
        } else {
            if (mid == 0u) {
                break;
            }
            hi = mid - 1u;
        }
    }
    return best;
}

/* Defensive saturation so a/b/c^2 sums stay exact in uint32 arithmetic. */
static int32_t clamp_axis_i32(int32_t v) {
    if (v > 32767) return 32767;
    if (v < -32767) return -32767;
    return v;
}

/* a^2 + b^2 + c^2 evaluated with signed squares widened to uint32 (|v| <= 32767
 * => each term <= 1.07e9, sum <= 3.2e9 < 2^32). */
static uint32_t sq_sum3(int32_t a, int32_t b, int32_t c) {
    const int32_t sa = clamp_axis_i32(a);
    const int32_t sb = clamp_axis_i32(b);
    const int32_t sc = clamp_axis_i32(c);
    return (uint32_t)(sa * sa) + (uint32_t)(sb * sb) + (uint32_t)(sc * sc);
}

/* Deterministic default derivation of the extended observation registers from a
 * classic 32-byte InputImage.  Used for test mode / on-board replay so the STM32
 * VM sees exactly what the PC host run_trace derives from the same frame
 * (compiler/reference_vm.py implements the identical table).
 *
 *   acc_x=acc_y=0, acc_z=acc_abs=acc_mg
 *   gyro_x=gyro_y=0, gyro_abs=|gyro_z_dps10|
 *   lin_acc=0 (no gravity-removal data in the frame), dt_ms=period_ms
 *   fid 15 (reserved) = 0
 */
void sensor_seed_ext_inputs(const InputImage *in, uint32_t period_ms) {
    if (in == 0) return;
    const int32_t gz = in->gyro_z_dps10;
    svm_set_ext_input(IN_EXT_ACC_X, 0);
    svm_set_ext_input(IN_EXT_ACC_Y, 0);
    svm_set_ext_input(IN_EXT_ACC_Z, in->acc_mg);
    svm_set_ext_input(IN_EXT_GYRO_X, 0);
    svm_set_ext_input(IN_EXT_GYRO_Y, 0);
    svm_set_ext_input(IN_EXT_GYRO_ABS, (int32_t)isqrt_u32(sq_sum3(gz, 0, 0)));
    {
        /* Replay-mode deterministic derivation: deviation of composite acc_mg from 1g (1000mg).
         * Live sensor mode overwrites IN_EXT_LIN_ACC with the true IIR gravity-subtracted vector. */
        int32_t d = (int32_t)in->acc_mg - 1000;
        svm_set_ext_input(IN_EXT_LIN_ACC, d < 0 ? -d : d);
    }
    svm_set_ext_input(IN_EXT_DT_MS, (int32_t)period_ms);
    svm_set_ext_input(IN_EXT_ACC_ABS, in->acc_mg);
    svm_set_ext_input(IN_EXT_RESERVED_15, 0);
}

#if NODE_IS_A
/* Microsecond-scale busy delay for software I2C recovery bit-banging (72 MHz). */
static void i2c_delay_short(void) {
    for (volatile int i = 0; i < 90; i++) __NOP();
}

/* Standard I2C bus recovery (9 SCL clock pulses + STOP condition) for cases where
 * the MCU was reset mid-I2C-byte while the MPU6050 (powered continuously on 3.3V)
 * remains stuck holding SDA low. Without this, MCU NRST never unlocks the slave. */
static void i2c1_bitbang_bus_recover(void) {
    GPIO_InitTypeDef g = {0};
    (void)HAL_I2C_DeInit(&g_hi2c1);

    /* PB6 = SCL, PB7 = SDA as open-drain outputs (release by writing SET) */
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_6 | GPIO_PIN_7, GPIO_PIN_SET);
    g.Pin = GPIO_PIN_6 | GPIO_PIN_7;
    g.Mode = GPIO_MODE_OUTPUT_OD;
    g.Speed = GPIO_SPEED_FREQ_HIGH;
    HAL_GPIO_Init(GPIOB, &g);
    i2c_delay_short();

    for (int clk = 0; clk < 9; clk++) {
        if (HAL_GPIO_ReadPin(GPIOB, GPIO_PIN_7) == GPIO_PIN_SET) break; /* SDA released */
        HAL_GPIO_WritePin(GPIOB, GPIO_PIN_6, GPIO_PIN_RESET);
        i2c_delay_short();
        HAL_GPIO_WritePin(GPIOB, GPIO_PIN_6, GPIO_PIN_SET);
        i2c_delay_short();
    }

    /* Issue STOP condition: SDA low while SCL high -> release SDA */
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_7, GPIO_PIN_RESET);
    i2c_delay_short();
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_6, GPIO_PIN_SET);
    i2c_delay_short();
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_7, GPIO_PIN_SET);
    i2c_delay_short();

    /* Restore AF open-drain I2C pins and peripheral */
    HAL_I2C_Init(&g_hi2c1);
}
#endif /* NODE_IS_A */

/* ----------------------------------------------------------- MPU driver (A) */

#if NODE_IS_A
static uint8_t s_mpu_ready;

static int mpu_write_u8(uint8_t reg, uint8_t val) {
    return (HAL_I2C_Mem_Write(&g_hi2c1, MPU6050_ADDR, reg, I2C_MEMADD_SIZE_8BIT, &val,
                              1, 50) == HAL_OK)
               ? 0
               : -1;
}

static int mpu_read_buf(uint8_t reg, uint8_t *buf, uint16_t len) {
    return (HAL_I2C_Mem_Read(&g_hi2c1, MPU6050_ADDR, reg, I2C_MEMADD_SIZE_8BIT, buf,
                             len, 50) == HAL_OK)
               ? 0
               : -1;
}

/* WHO_AM_I check + the five configuration registers required by the spec. */
static int mpu_init(void) {
    static const uint8_t cfg[][2] = {
        {0x6B, 0x01}, /* PWR_MGMT_1: leave sleep, PLL with gyro X   */
        {0x1A, 0x03}, /* CONFIG: DLPF ~44 Hz                        */
        {0x19, 0x09}, /* SMPLRT_DIV: 1 kHz / 10 = 100 Hz            */
        {0x1C, 0x00}, /* ACCEL_CONFIG: +-2 g                        */
        {0x1B, 0x00}, /* GYRO_CONFIG: +-250 dps                     */
    };
    uint8_t who = 0;
    if (mpu_read_buf(MPU6050_WHO_AM_I, &who, 1) != 0) return -1;
    if (who != MPU6050_EXPECT_WHO) return -2;
    for (size_t i = 0; i < sizeof(cfg) / sizeof(cfg[0]); i++) {
        if (mpu_write_u8(cfg[i][0], cfg[i][1]) != 0) return -3;
    }
    return 0;
}

static int16_t be16(const uint8_t *p) {
    return (int16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}

/* One 14-byte burst from 0x3B -> raw axes + ABI-unit values.
 * Accel/gyro conversions are pure integer (raw * 1000 / 16384 mg and
 * raw * 10 / 131 dps10) to keep the flash footprint flat: C99 division
 * truncates toward zero exactly like the previous float32 formulas did for
 * every int16 input, so gyro_z_dps10 keeps its old numeric behaviour. */
typedef struct {
    int16_t ax_lsb, ay_lsb, az_lsb;
    int16_t gx_lsb, gy_lsb, gz_lsb;
    int32_t ax_mg, ay_mg, az_mg;
    int32_t gx_dps10, gy_dps10, gz_dps10;
} mpu_sample_t;

static int mpu_read_sample(mpu_sample_t *s) {
    uint8_t raw[14];
    if (mpu_read_buf(0x3B, raw, sizeof(raw)) != 0) return -1;
    s->ax_lsb = be16(&raw[0]);
    s->ay_lsb = be16(&raw[2]);
    s->az_lsb = be16(&raw[4]);
    /* raw[6..7] = temperature (unused) */
    s->gx_lsb = be16(&raw[8]);
    s->gy_lsb = be16(&raw[10]);
    s->gz_lsb = be16(&raw[12]);

    s->ax_mg = ((int32_t)s->ax_lsb * 1000) / 16384;
    s->ay_mg = ((int32_t)s->ay_lsb * 1000) / 16384;
    s->az_mg = ((int32_t)s->az_lsb * 1000) / 16384;
    s->gx_dps10 = ((int32_t)s->gx_lsb * 10) / 131;
    s->gy_dps10 = ((int32_t)s->gy_lsb * 10) / 131;
    s->gz_dps10 = ((int32_t)s->gz_lsb * 10) / 131;
    return 0;
}

/* Tilt angles (centi-degrees) keep the original atan2 formula bit-for-bit. */
static int32_t mpu_pitch_cdeg(const mpu_sample_t *s) {
    return (int32_t)(atan2f((float)s->ay_lsb, (float)s->az_lsb) *
                     MPU_RAD_TO_DEG * 100.0f);
}

static int32_t mpu_roll_cdeg(const mpu_sample_t *s) {
    return (int32_t)(atan2f((float)s->ax_lsb, (float)s->az_lsb) *
                     MPU_RAD_TO_DEG * 100.0f);
}

/* Accelerometer vector magnitude in mg (original float formula preserved). */
static int32_t mpu_acc_mg(const mpu_sample_t *s) {
    const float fx = (float)s->ax_lsb;
    const float fy = (float)s->ay_lsb;
    const float fz = (float)s->az_lsb;
    return (int32_t)(sqrtf(fx * fx + fy * fy + fz * fz) * 1000.0f /
                     MPU_ACC_LSB_PER_G);
}
#endif /* NODE_IS_A */

/* ------------------------------------------------------------- filtering  */

#if NODE_IS_A
typedef struct {
    int32_t pitch[MPU_FILTER_LEN];
    int32_t roll[MPU_FILTER_LEN];
    int32_t acc[MPU_FILTER_LEN];
    uint8_t pos;
} avg4_t;

static void avg4_push(avg4_t *f, int32_t p, int32_t r, int32_t a) {
    f->pitch[f->pos] = p;
    f->roll[f->pos] = r;
    f->acc[f->pos] = a;
    f->pos = (uint8_t)((f->pos + 1u) % MPU_FILTER_LEN);
}

static void avg4_value(const avg4_t *f, int32_t *p, int32_t *r, int32_t *a) {
    int32_t sp = 0, sr = 0, sa = 0;
    for (uint8_t i = 0; i < MPU_FILTER_LEN; i++) {
        sp += f->pitch[i];
        sr += f->roll[i];
        sa += f->acc[i];
    }
    *p = sp / (int32_t)MPU_FILTER_LEN;
    *r = sr / (int32_t)MPU_FILTER_LEN;
    *a = sa / (int32_t)MPU_FILTER_LEN;
}

/* ------------------------------------------ SLIR 2.0 extended observations */

/* Gravity estimate in mg, first order low pass with the frozen 1/8 gain:
 *   g_est += (acc - g_est) / 8      (per fresh sample, integer arithmetic)
 * Initialised "level" (+1 g on Z) so the first lin_acc sample is meaningful. */
static int32_t s_grav_x;
static int32_t s_grav_y;
static int32_t s_grav_z = 1000;
static uint32_t s_ext_last_sample_ms;
static uint8_t s_ext_dt_init;

/* Publish LD_IN fid 6..14 for one fresh MPU sample.  Runs in the sensor task;
 * every svm_set_ext_input() is a single 32-bit store, so the control task (even
 * preempting mid-sequence) always reads a well formed int32 -- never a torn one.
 * fid 15 stays reserved/0 (seed helper only). */
static void sensor_publish_ext(const mpu_sample_t *s, uint32_t now_ms) {
    s_grav_x += (s->ax_mg - s_grav_x) / 8;
    s_grav_y += (s->ay_mg - s_grav_y) / 8;
    s_grav_z += (s->az_mg - s_grav_z) / 8;

    /* Gravity-removed linear acceleration magnitude (mg). */
    const int32_t lin_acc = (int32_t)isqrt_u32(
        sq_sum3(s->ax_mg - s_grav_x, s->ay_mg - s_grav_y, s->az_mg - s_grav_z));
    /* Three-axis angular velocity magnitude (dps10). */
    const int32_t gyro_abs =
        (int32_t)isqrt_u32(sq_sum3(s->gx_dps10, s->gy_dps10, s->gz_dps10));
    /* Accelerometer vector magnitude (mg). */
    const int32_t acc_abs =
        (int32_t)isqrt_u32(sq_sum3(s->ax_mg, s->ay_mg, s->az_mg));

    uint32_t dt_ms = 20u; /* very first sample: nominal sensor period */
    if (s_ext_dt_init != 0u) {
        dt_ms = now_ms - s_ext_last_sample_ms;
    }
    s_ext_dt_init = 1u;
    s_ext_last_sample_ms = now_ms;

    svm_set_ext_input(IN_EXT_ACC_X, s->ax_mg);
    svm_set_ext_input(IN_EXT_ACC_Y, s->ay_mg);
    svm_set_ext_input(IN_EXT_ACC_Z, s->az_mg);
    svm_set_ext_input(IN_EXT_GYRO_X, s->gx_dps10);
    svm_set_ext_input(IN_EXT_GYRO_Y, s->gy_dps10);
    svm_set_ext_input(IN_EXT_GYRO_ABS, gyro_abs);
    svm_set_ext_input(IN_EXT_LIN_ACC, lin_acc);
    svm_set_ext_input(IN_EXT_DT_MS, (int32_t)dt_ms);
    svm_set_ext_input(IN_EXT_ACC_ABS, acc_abs);
}
#endif /* NODE_IS_A */

/* ----------------------------------------------------------- buttons      */

typedef struct {
    uint8_t raw;
    uint8_t stable;
    uint8_t count;
} debounce_t;

static debounce_t s_btn[2];

static void debounce_step(debounce_t *d, uint8_t raw) {
    if (raw != d->raw) {
        d->raw = raw;
        d->count = 0;
        return;
    }
    if (d->raw == d->stable) {
        d->count = 0;
        return;
    }
    if (++d->count >= BUTTON_DEBOUNCE_SAMPLES) {
        d->stable = d->raw;
        d->count = 0;
    }
}

/* ------------------------------------------------------------- publish     */

static void publish_snapshot(const InputImage *img) {
    uint8_t next = (uint8_t)(1u - g_sensor.active_idx);
    g_sensor.img[next] = *img;
    __DMB();
    g_sensor.active_idx = next;
}

void app_sensor_snapshot(InputImage *out) {
    taskENTER_CRITICAL();
    uint8_t idx = g_sensor.active_idx;
    *out = g_sensor.img[idx];
    taskEXIT_CRITICAL();
}

void sensor_set_peer_input(const InputImage *in, uint32_t now_ms) {
    taskENTER_CRITICAL();
    g_sensor.peer_in = *in;
    g_sensor.peer_last_ms = now_ms;
    g_sensor.peer_seen = 1u;
    taskEXIT_CRITICAL();
}

/* --------------------------------------------------------------- task      */

#if NODE_IS_A
static avg4_t s_filter;
static int s_last_who_ok;
static uint32_t s_next_mpu_retry_ms;
static uint32_t s_last_recover_ms;
static uint32_t s_i2c_err_streak;
#endif


static void sensor_task(void *arg) {
    (void)arg;
    InputImage img;
    memset(&img, 0, sizeof(img));

    for (;;) {
        const uint32_t now = board_uptime_ms();

        /* Debounced buttons (both nodes). */
        for (uint8_t i = 0; i < 2u; i++) {
            debounce_step(&s_btn[i], board_button_raw(i));
        }
        g_sensor.btn0 = s_btn[0].stable;
        g_sensor.btn1 = s_btn[1].stable;

#if NODE_IS_A
        int32_t p = 0, r = 0, a = 0, gz = 0;
        mpu_sample_t s;
        int ok = 0;
        memset(&s, 0, sizeof(s));
        if (!s_mpu_ready) {
            /* Throttle MPU re-init attempts to once per 500 ms so I2C NACK
             * timeouts never monopolize the CPU. */
            if ((int32_t)(now - s_next_mpu_retry_ms) >= 0) {
                s_next_mpu_retry_ms = now + 500u;
                i2c1_bitbang_bus_recover();
                if (mpu_init() == 0) {
                    s_mpu_ready = 1;
                    s_last_who_ok = 1;
                }
            }
        }
        if (s_mpu_ready) {
            if (mpu_read_sample(&s) == 0) {
                p = mpu_pitch_cdeg(&s);
                r = mpu_roll_cdeg(&s);
                a = mpu_acc_mg(&s);
                gz = s.gz_dps10;
                /* SLIR 2.0: publish the three-axis / magnitude observations
                 * before the next control tick can read them. */
                sensor_publish_ext(&s, now);
                avg4_push(&s_filter, p, r, a);
                s_i2c_err_streak = 0;
                g_sensor.last_i2c_ok_ms = now;
                ok = 1;
            } else {
                s_i2c_err_streak++;
                if (s_i2c_err_streak >= 3u &&
                    (uint32_t)(now - s_last_recover_ms) >= I2C_RECOVER_PERIOD_MS) {
                    /* Bus recovery: re-init I2C1 and re-configure the sensor. */
                    s_last_recover_ms = now;
                    s_i2c_err_streak = 0;
                    (void)HAL_I2C_DeInit(&g_hi2c1);
                    (void)HAL_I2C_Init(&g_hi2c1);
                    s_mpu_ready = 0;
                    g_sensor.i2c_err_cnt++;
                    i2c1_bitbang_bus_recover();
                }
            }
        }
        avg4_value(&s_filter, &p, &r, &a);
        const uint32_t last_ok = g_sensor.last_i2c_ok_ms;
        g_sensor.mpu_ok = (ok || (last_ok != 0u && (uint32_t)(now - last_ok) <= SAFETY_MPU_STALE_MS))
                              ? 1u
                              : 0u;
        g_sensor.mpu_stale =
            (g_sensor.mpu_ok && s_last_who_ok) ? 0u : 1u;

        img.seq = ++g_sensor.sample_seq;
        img.tick_ms = now;
        img.pitch_cdeg = p;
        img.roll_cdeg = r;
        img.acc_mg = a;
        img.gyro_z_dps10 = gz;
        img.ext_lux = 0;
        img.flags = (uint32_t)(g_sensor.btn0 ? IN_FLAG_BTN0 : 0u) |
                    (uint32_t)(g_sensor.btn1 ? IN_FLAG_BTN1 : 0u) |
                    (uint32_t)(g_sensor.mpu_ok ? IN_FLAG_MPU_OK : 0u) |
                    (uint32_t)(g_sensor.mpu_stale ? IN_FLAG_MPU_STALE : 0u);
        publish_snapshot(&img);

        /* Node A -> node B direct-link input snapshot. */
        (void)app_send_frame(APP_UART_PEER, MSG_PEER_INPUT, ADDR_STM32_B,
                             (uint16_t)(img.seq & 0xFFFFu), &img, sizeof(img));
#else
        /* Node B: mirror node A's snapshot; stale after PEER_STALE_MS. */
        InputImage peer;
        uint32_t peer_ms;
        uint8_t seen;
        taskENTER_CRITICAL();
        peer = g_sensor.peer_in;
        peer_ms = g_sensor.peer_last_ms;
        seen = g_sensor.peer_seen;
        taskEXIT_CRITICAL();

        const int fresh = (seen != 0u) && ((uint32_t)(now - peer_ms) <= PEER_STALE_MS);
        g_sensor.mpu_ok = fresh ? 1u : 0u;
        g_sensor.mpu_stale = fresh ? 0u : 1u;

        img.seq = ++g_sensor.sample_seq;
        img.tick_ms = now;
        img.pitch_cdeg = peer.pitch_cdeg;
        img.roll_cdeg = peer.roll_cdeg;
        img.acc_mg = peer.acc_mg;
        img.gyro_z_dps10 = peer.gyro_z_dps10;
        img.ext_lux = peer.ext_lux;
        img.flags = (uint32_t)(g_sensor.btn0 ? IN_FLAG_BTN0 : 0u) |
                    (uint32_t)(g_sensor.btn1 ? IN_FLAG_BTN1 : 0u) |
                    (uint32_t)(fresh ? IN_FLAG_MPU_OK : 0u) |
                    (uint32_t)(fresh ? 0u : IN_FLAG_MPU_STALE);
        publish_snapshot(&img);

        /* No IMU on node B: derive the same deterministic extended values the
         * PC host would derive from this classic InputImage (acc_z=acc_mg,
         * gyro_abs=|gyro_z|, lin_acc=0, dt=20 ms) so B scripts stay sane. */
        sensor_seed_ext_inputs(&img, SENSOR_PERIOD_MS);
#endif

        /* Relative delay guarantees a minimum 20 ms yield every iteration even
         * when an I2C transaction stalls beyond the 20 ms period (whereas an
         * overdue vTaskDelayUntil would never block and would starve comm/control). */
        vTaskDelay(pdMS_TO_TICKS(SENSOR_PERIOD_MS));
    }
}

void sensor_task_start(void) {
    memset(&g_sensor, 0, sizeof(g_sensor));
    /* Priority P1 (lowest app task): sensor faults can never starve Safety Kernel. */
    configASSERT(xTaskCreate(sensor_task, "sensor", 256, 0, tskIDLE_PRIORITY + 1, 0) == pdPASS);
}
