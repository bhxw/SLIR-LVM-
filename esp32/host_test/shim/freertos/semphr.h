/* Host-test shim: mutexes are no-ops (single threaded test). */
#ifndef TL_SHIM_SEMPHR_H
#define TL_SHIM_SEMPHR_H

#include "freertos/FreeRTOS.h"

static inline SemaphoreHandle_t xSemaphoreCreateMutex(void)
{
    return (SemaphoreHandle_t)(uintptr_t)1;
}

static inline int xSemaphoreTake(SemaphoreHandle_t m, TickType_t ticks)
{
    (void)m;
    (void)ticks;
    return pdTRUE;
}

static inline int xSemaphoreGive(SemaphoreHandle_t m)
{
    (void)m;
    return pdTRUE;
}

#endif /* TL_SHIM_SEMPHR_H */
