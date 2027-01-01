/* Host-test shim: minimal FreeRTOS surface used by bridge_proto.c. */
#ifndef TL_SHIM_FREERTOS_H
#define TL_SHIM_FREERTOS_H

#include <stdbool.h>
#include <stdint.h>

typedef uint32_t TickType_t;
typedef void *SemaphoreHandle_t;
typedef void *TaskHandle_t;

#define pdTRUE 1
#define pdFALSE 0
#define pdPASS 1
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
#define portMAX_DELAY 0xFFFFFFFFu
#define pdTICKS_TO_MS(t) ((uint32_t)(t))

#endif /* TL_SHIM_FREERTOS_H */
