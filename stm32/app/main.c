/* TrustLogic STM32F103C8T6 node firmware entry point.
 *
 * Boot flow: HAL + clocks + peripherals -> flash script scan -> activate the
 * highest-seq *confirmed* script (or the builtin safe default) -> create the
 * FreeRTOS tasks -> start the scheduler. The first 15 s after boot the comm
 * task also emits APP_HELLO (MSG_PONG) every 500 ms so the ESP32 can detect a
 * freshly flashed application without any host command.
 */
#include "FreeRTOS.h"
#include "task.h"

#include "app_config.h"
#include "app_proto.h"
#include "app_state.h"
#include "board.h"
#include "fault.h"

/* ------------------------------------------------------------------ hooks */

void vApplicationMallocFailedHook(void) {
    /* Persist a distinct marker in the .noinit record before resetting. */
    fault_capture(0, 0xFFFFFFFFu);
    g_fault_rec.cfsr = 0xA5A50001u; /* "heap exhausted" marker */
    board_led_alert();
    for (volatile uint32_t i = 0; i < 200000u; i++) {
    }
    NVIC_SystemReset();
    for (;;) {
    }
}

void vApplicationStackOverflowHook(TaskHandle_t xTask, char *pcTaskName) {
    (void)xTask;
    (void)pcTaskName;
    fault_capture(0, 0xFFFFFFFFu);
    g_fault_rec.cfsr = 0xA5A50002u; /* "task stack overflow" marker */
    board_led_alert();
    for (volatile uint32_t i = 0; i < 200000u; i++) {
    }
    NVIC_SystemReset();
    for (;;) {
    }
}

void vApplicationIdleHook(void) {
    /* nothing to do; the idle task just keeps the priority floor */
}

/* ------------------------------------------------------------------- main */


int main(void) {
    if (board_init() != 0) {
        board_led_alert();
        NVIC_SystemReset();
    }

    /* Flash script store: HAL flash port + HMAC/validator verification. */
    pkg_ops_init();
    vmtest_init();
    proto_init();

    /* The control task object also creates g_state_mutex, needed before the
     * boot-time activation below. */
    control_task_start();
    pkg_ops_boot_activate();

    sensor_task_start();
    comm_task_start();

    board_uart_enable_rx();

    if (fault_record_present()) {
        app_send_fault_event(EV_HARDFAULT_SEEN, (uint16_t)g_fault_rec.count, 0u,
                             g_fault_rec.cfsr);
    }

    vTaskStartScheduler();

    /* Only reachable when the heap is too small to start the scheduler. */
    for (;;) {
        board_led_alert();
    }
}
