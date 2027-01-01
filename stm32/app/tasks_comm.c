/* Comm task: COBS protocol poll, TX flush and housekeeping.
 * Priority P2: below Safety Kernel control task (P3), above sensor task (P1),
 * so heartbeats, rollbacks and command ACKs are never starved by sensor I/O.
 */
#include "app_state.h"
#include "app_proto.h"
#include "board.h"

#define COMM_POLL_MS 5u

static void comm_task(void *arg) {
    (void)arg;
    TickType_t wake = xTaskGetTickCount();
    for (;;) {
        proto_poll();
        proto_flush_tx();
        proto_housekeeping(board_uptime_ms());
        vTaskDelayUntil(&wake, pdMS_TO_TICKS(COMM_POLL_MS));
    }
}

void comm_task_start(void) {
    configASSERT(xTaskCreate(comm_task, "comm", 384, 0, tskIDLE_PRIORITY + 2, 0) == pdPASS);
}
