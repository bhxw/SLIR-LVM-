/* Host-test shim: task delay / create are no-ops. */
#ifndef TL_SHIM_TASK_H
#define TL_SHIM_TASK_H

#include "freertos/FreeRTOS.h"

static inline void vTaskDelay(TickType_t ticks)
{
    (void)ticks;
}

#endif /* TL_SHIM_TASK_H */
