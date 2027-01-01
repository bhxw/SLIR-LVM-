/* Persistent (never cleared by the C startup code) fault record.
 *
 * .noinit lives in NOLOAD RAM: the GCC startup file only zeroes .bss, so the
 * record survives a HardFault + NVIC_SystemReset() and can be reported after
 * the next boot (MSG_PONG reset_cause / MSG_TELEMETRY last_err).
 */
#ifndef APP_FAULT_H
#define APP_FAULT_H

#include <stdint.h>

#define FAULT_MAGIC 0xDEADFA17u

typedef struct {
    uint32_t magic;      /* FAULT_MAGIC when a fault was captured              */
    uint32_t count;      /* number of captured faults since last power cycle   */
    uint32_t cfsr;       /* SCB->CFSR                                          */
    uint32_t hfsr;       /* SCB->HFSR                                          */
    uint32_t mmfar;      /* SCB->MMFAR                                         */
    uint32_t bfar;       /* SCB->BFAR                                          */
    uint32_t pc;         /* stacked PC of the faulting instruction             */
    uint32_t lr;         /* stacked LR                                         */
    uint32_t psr;        /* stacked xPSR                                       */
    uint32_t exc_return; /* EXC_RETURN taken from LR at fault entry            */
    uint32_t rcc_csr;    /* RCC reset-cause snapshot at fault time             */
} fault_record_t;

extern fault_record_t g_fault_rec;

/* Called from the naked HardFault_Handler with the correct stack frame. */
void fault_capture(uint32_t *frame, uint32_t exc_return);

/* 1 if a fault record from a previous run is present (read at boot only). */
int fault_record_present(void);

#endif /* APP_FAULT_H */
