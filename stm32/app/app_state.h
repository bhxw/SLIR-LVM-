/* Shared firmware state and cross-module API.
 *
 * Ownership:
 *   g_sensor  : written by sensor_task, read via app_sensor_snapshot()
 *   g_ctl     : owned by control_task, every access guarded by g_state_mutex
 *   proto/comm: UART rings + tx queue + flash staging (comm_task only)
 */
#ifndef APP_STATE_H
#define APP_STATE_H

#include "FreeRTOS.h"
#include "queue.h"
#include "semphr.h"
#include "task.h"

#include "app_config.h"
#include "safevm.h"
#include "safevm_compat.h"
#include "script_store.h"
#include "uart_ring.h"

#define APP_SLOT_NONE 0xFFFFFFFFu

/* ------------------------------------------------------------------ sensor */

typedef struct {
    InputImage img[2]; /* double buffered snapshot, published via img_idx */
    volatile uint8_t active_idx;
    volatile uint32_t sample_seq;
    volatile uint32_t last_i2c_ok_ms;
    volatile uint8_t mpu_ok;    /* 1 = MPU6050 answered WHO_AM_I and data is fresh */
    volatile uint8_t mpu_stale; /* 1 = no successful sample for > 200 ms          */
    volatile uint8_t btn0;      /* debounced, 1 = pressed                         */
    volatile uint8_t btn1;      /* debounced, 1 = pressed (emergency stop)        */
    volatile uint32_t i2c_err_cnt;

    /* Node B only: latest snapshot received from node A over USART3. */
    InputImage peer_in;
    volatile uint32_t peer_last_ms;
    volatile uint8_t peer_seen;
} sensor_state_t;

extern sensor_state_t g_sensor;

/* ------------------------------------------------------------ control side */

typedef struct {
    /* Active SafeVM instance and its flash-resident package. */
    SvmContext active_vm;
    const uint8_t *active_body;
    uint16_t active_body_len;
    uint16_t active_max_steps;
    uint32_t active_caps_read;
    uint32_t active_caps_write;
    uint8_t active_loaded;   /* 1 = active_vm configured (script or builtin)  */
    uint8_t active_is_trial; /* 1 = activated but not yet confirmed           */

    /* Shadow (node B / co-verification) instance: never drives real outputs. */
    SvmContext shadow_vm;
    const uint8_t *shadow_body;
    uint16_t shadow_body_len;
    uint16_t shadow_max_steps;
    uint32_t shadow_caps_read;
    uint32_t shadow_caps_write;
    uint8_t shadow_loaded;
    uint8_t shadow_enabled;
    uint8_t shadow_valid;
    OutputImage shadow_out;
    SafetyState shadow_safety;

    uint8_t exec_mode; /* 0 = SafeVM script, 1 = C user_hook (L0/L1)         */
    uint8_t test_mode; /* 1 = VM input comes from test_in                    */
    uint8_t flash_busy; /* package install in progress -> hold actuators      */
    uint8_t state;      /* TELEM_STATE_* reported in telemetry                 */

    OutputImage cur_out; /* last approved (post safety kernel) output          */
    OutputImage cand;    /* candidate buffer handed to the VM/user hook        */
    SafetyState safety;

    InputImage test_in; /* MSG_TEST_INPUT shadow input                        */

    uint32_t active_seq;
    uint32_t active_slot; /* APP_SLOT_NONE = builtin safe default             */
    uint32_t period_ms;
    uint32_t vm_fault_cnt;
    uint32_t fault_streak; /* consecutive faults of a confirmed script        */
    uint32_t rollback_cnt;
    uint32_t last_err;
} control_state_t;

extern control_state_t g_ctl;
extern SemaphoreHandle_t g_state_mutex;

int app_lock(uint32_t timeout_ms);
void app_unlock(void);

/* ------------------------------------------------------------- comm side */

typedef struct {
    uint8_t uart; /* APP_UART_* */
    uint8_t type;
    uint8_t dst;
    uint8_t len;
    uint16_t seq;
    uint8_t payload[TX_ITEM_PAYLOAD];
} tx_item_t;

extern QueueHandle_t g_tx_queue;

/* Enqueue a frame for transmission (never blocks; drops on a full queue). */
int app_send_frame(uint8_t uart, uint8_t type, uint8_t dst, uint16_t seq,
                   const void *payload, uint16_t len);

/* Unsolicited MSG_FAULT_EVENT with '<HHII' payload (12 B). */
void app_send_fault_event(uint16_t err_code, uint16_t fault_cnt, uint32_t seq,
                          uint32_t detail);

/* ---------------------------------------------------- sensor task API */

void sensor_task_start(void);
void app_sensor_snapshot(InputImage *out);
void sensor_set_peer_input(const InputImage *in, uint32_t now_ms);
/* SLIR 2.0 extended observation registers (LD_IN fid 6..15).
 * Production path: the sensor task publishes the real MPU6050 axes through
 * svm_set_ext_input() (node A) or the deterministic mirror (node B).
 * Test/replay path (test mode, MSG_TEST_RUN(_FULL)) must call this helper with
 * the replayed InputImage so the on-board VM reads exactly the same values the
 * PC host run_trace derives for that frame. */
void sensor_seed_ext_inputs(const InputImage *in, uint32_t period_ms);
uint32_t app_now_ms(void);

/* --------------------------------------------------- control task API */

void control_task_start(void);
void ctl_set_exec_mode(uint8_t mode);
void ctl_set_test_mode(uint8_t on);
void ctl_set_test_input(const InputImage *in);
int ctl_set_shadow(uint8_t on); /* returns 0 on success */
int ctl_set_shadow_pkg(const uint8_t *pkg, uint32_t pkg_len, uint32_t seq); /* load explicit package into shadow VM */
/* Activate a package (whole signed package pointer, flash XIP or RAM).
 * Caller must hold g_state_mutex. Returns 0 on success. */
int ctl_activate(const uint8_t *pkg, uint32_t pkg_len, uint32_t seq, uint32_t slot,
                 uint8_t trial);
void ctl_use_builtin_default(uint32_t reason);
/* Roll back to the last confirmed page (or builtin default); caller holds lock. */
void ctl_rollback_locked(uint32_t reason);

/* ------------------------------------------------------- comm task API */

void comm_task_start(void);

/* ------------------------------------------------------ protocol/TX API */

void proto_init(void);        /* creates the TX queue (before tasks start) */
void proto_poll(void);        /* drain both UART rings + dispatch           */
void proto_flush_tx(void);    /* transmit queued frames                     */
void proto_housekeeping(uint32_t now_ms); /* APP_HELLO + periodic telemetry */
void proto_send_telemetry(void);

/* ------------------------------------------------------- package ops API */

void pkg_ops_init(void);
script_store_t *pkg_ops_store(void);
void pkg_ops_boot_activate(void);
/* Flash XIP pointer to the full signed package of a slot (NULL if unmapped). */
const uint8_t *pkg_ops_pkg_ptr(int32_t slot);

/* ------------------------------------------------------- test VM API */

void vmtest_init(void);
void vmtest_reset_raw(void);

#endif /* APP_STATE_H */
