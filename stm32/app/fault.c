#include "fault.h"

#include "stm32f1xx.h"

/* NOLOAD, outside .bss -> preserved across NVIC_SystemReset(). */
fault_record_t g_fault_rec __attribute__((section(".noinit")));

void fault_capture(uint32_t *frame, uint32_t exc_return) {
    if (g_fault_rec.magic != FAULT_MAGIC) {
        g_fault_rec.magic = FAULT_MAGIC;
        g_fault_rec.count = 0;
    }
    g_fault_rec.count++;
    g_fault_rec.cfsr = SCB->CFSR;
    g_fault_rec.hfsr = SCB->HFSR;
    g_fault_rec.mmfar = SCB->MMFAR;
    g_fault_rec.bfar = SCB->BFAR;
    if (frame != 0) {
        g_fault_rec.pc = frame[6];
        g_fault_rec.lr = frame[5];
        g_fault_rec.psr = frame[7];
    }
    g_fault_rec.exc_return = exc_return;
    g_fault_rec.rcc_csr = RCC->CSR;
    SCB->CFSR = 0xFFFFFFFFu; /* clear sticky fault flags before reset */
    SCB->HFSR = SCB->HFSR;
}

int fault_record_present(void) {
    return (g_fault_rec.magic == FAULT_MAGIC) ? 1 : 0;
}
