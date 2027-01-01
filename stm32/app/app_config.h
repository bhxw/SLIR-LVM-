/* TrustLogic STM32F103C8T6 firmware ??node-wide configuration.
 *
 * Node A (TRUSTLOGIC_NODE_ID == 1): MPU6050 on I2C1, buttons on PA0/PA1,
 *                                   upstream link USART1 (ESP32), peer link USART3 -> B.
 * Node B (TRUSTLOGIC_NODE_ID == 2): no MPU6050 (mirrors A snapshot over USART3),
 *                                   buttons on PB1/PB0, upstream link USART1 (ESP32),
 *                                   peer link USART3 -> A.
 *
 * The wire protocol itself is frozen in trustlogic/spec/wire_and_semantics.md and
 * trustlogic/runtime_c/include/safevm_abi.h. This header only holds board/task
 * constants and the *internal* direct-link message id (never sent over the PC wire).
 */
#ifndef APP_CONFIG_H
#define APP_CONFIG_H

#include <stdint.h>
#include "safevm_compat.h"

#ifndef TRUSTLOGIC_NODE_ID
#define TRUSTLOGIC_NODE_ID 1
#endif

#if (TRUSTLOGIC_NODE_ID != 1) && (TRUSTLOGIC_NODE_ID != 2)
#error "TRUSTLOGIC_NODE_ID must be 1 (node A) or 2 (node B)"
#endif

/* Reported in MSG_PONG payload byte 8..11 (fw_build_id). */
#ifndef TRUSTLOGIC_BUILD_ID
#define TRUSTLOGIC_BUILD_ID 0x00010807u
#endif

#if TRUSTLOGIC_NODE_ID == 1
#define NODE_ADDR ADDR_STM32_A
#define NODE_PKG_ID NODE_A_PKG
#define NODE_IS_A 1
#else
#define NODE_ADDR ADDR_STM32_B
#define NODE_PKG_ID NODE_B_PKG
#define NODE_IS_A 0
#endif

/* Internal USART3 (A<->B) message: a full InputImage snapshot.
 * Deliberately outside the frozen 0x01..0x35 range of wire_and_semantics.md;
 * it is never forwarded to the PC wire as-is. */
#define MSG_PEER_INPUT 0x7Eu

/* Logical UART ids used by the TX queue (comm task is the only transmitter). */
#define APP_UART1_BAUD 115200u /* app link baud: matches AN3155 115200 physical robustness */
#define APP_UART_ESP32 1u /* USART1: ESP32 bridge / PC */
#define APP_UART_PEER 3u  /* USART3: direct A<->B interconnect */

/* ---- Timing budget (all periods in ms, FreeRTOS tick = 1 ms) ---------------- */
#define SENSOR_PERIOD_MS 20u
#define CONTROL_BASE_PERIOD_MS 20u /* safety kernel + LED refresh cadence       */
#define PEER_PERIOD_MS 20u         /* A->B input snapshot cadence               */
#define PEER_STALE_MS 500u         /* B treats peer input older than this as lost */
#define TELEMETRY_PERIOD_MS 200u   /* 5 Hz telemetry to ESP32 -> PC             */
#define HELLO_PERIOD_MS 500u       /* APP_HELLO cadence for first 15 s          */
#define HELLO_WINDOW_MS 15000u
#define I2C_RECOVER_PERIOD_MS 500u
#define BUTTON_DEBOUNCE_SAMPLES 2u /* 2 consecutive 20 ms samples = 40 ms       */
#define VM_FAULT_STREAK_LIMIT 3u   /* confirmed script -> builtin default       */

/* PERIOD_CODES[] from compiler/constants.py: period_code -> period_ms. */
#define PERIOD_CODE_COUNT 6u
#define PERIOD_CODE_DEFAULT 1u
#define PERIOD_MS_DEFAULT 50u
/* Period used by the builtin safe default logic (no script active). */
#define SAFETY_DEFAULT_PERIOD_MS PERIOD_MS_DEFAULT
extern const uint16_t g_period_codes[PERIOD_CODE_COUNT];

/* ---- RAM budgets (compile-time documentation, see map file for reality) ----- */
#define UART_RX_RING_SIZE 1024u   /* per UART, IRQ producer / task consumer     */
#define TX_QUEUE_LEN 6u           /* telemetry/event/pong/peer frames           */
#define TX_ITEM_PAYLOAD 64u       /* largest queued payload (TelemetryPayload)  */
#define COMM_SCRATCH_PAYLOAD 512u /* dispatch response payload scratch         */

/* ---- Board level constants -------------------------------------------------- */
#define MPU6050_ADDR (0x68u << 1)
#define MPU6050_WHO_AM_I 0x75u
#define MPU6050_EXPECT_WHO 0x68u
#define SERVO_PWM_MIN_US 500u
#define SERVO_PWM_MAX_US 2500u
#define SERVO_PERIOD_US 20000u

#define TELEM_STATE_BOOT 0u
#define TELEM_STATE_RUN 1u
#define TELEM_STATE_TEST 2u
#define TELEM_STATE_SAFE_HOLD 3u
#define TELEM_STATE_SHADOW 4u

/* TelemetryFlags bit assignments (TelemetryPayload.flags). */
#define TELEM_FLAG_SCRIPT_ACTIVE 0x0001u
#define TELEM_FLAG_SHADOW_VALID 0x0002u
#define TELEM_FLAG_TEST_MODE 0x0004u
#define TELEM_FLAG_EXEC_C_HOOK 0x0008u
#define TELEM_FLAG_FLASH_BUSY 0x0010u
#define TELEM_FLAG_PEER_FRESH 0x0020u
#define TELEM_FLAG_FAULT_RECORD 0x0040u

/* Event codes sent through MSG_FAULT_EVENT->err_code. */
#define EV_ROLLBACK_TRIAL 1u   /* trial script faulted -> auto rollback      */
#define EV_FALLBACK_DEFAULT 2u /* confirmed script faulted 3x -> builtin     */
#define EV_FLASH_WRITE_FAIL 3u /* package write/verify failed                */
#define EV_MPU_LOST 4u
#define EV_HARDFAULT_SEEN 5u
#define EV_ROLLBACK_CMD 6u  /* MSG_PKG_ROLLBACK from the host              */

#endif /* APP_CONFIG_H */
