/* Interrupt vectors owned by the firmware: SysTick (HAL + FreeRTOS), USART RX,
 * and the fault handlers that persist a fault record then reset the MCU.
 */
#include "stm32f1xx_hal.h"

#include "FreeRTOS.h"
#include "task.h"

#include "app_config.h"
#include "board.h"
#include "fault.h"

/* Provided by portable/GCC/ARM_CM3/port.c */
extern void xPortSysTickHandler(void);

/* The firmware links with -nostartfiles (the toolchain crt0 would drag newlib
 * stdio/atexit state into RAM). __libc_init_array() still needs these hooks. */
void _init(void) {}
void _fini(void) {}

/* ------------------------------------------------------------------ SysTick */

void SysTick_Handler(void) {
    HAL_IncTick();
    if (xTaskGetSchedulerState() != taskSCHEDULER_NOT_STARTED) {
        xPortSysTickHandler();
    }
}

/* ------------------------------------------------------------------- USARTs */

static inline void usart_rx_isr(USART_TypeDef *inst, uart_ring_t *ring) {
    uint32_t sr = inst->SR;
    if ((sr & USART_SR_RXNE) != 0u) {
        uint8_t b = (uint8_t)(inst->DR & 0xFFu);
        (void)uart_ring_push_isr(ring, b);
    } else if ((sr & (USART_SR_ORE | USART_SR_FE | USART_SR_NE | USART_SR_PE)) != 0u) {
        (void)inst->DR; /* reading SR+DR clears the error flags */
        ring->err_cnt++;
    }
}

void USART1_IRQHandler(void) { usart_rx_isr(USART1, board_ring_esp32()); }

void USART3_IRQHandler(void) { usart_rx_isr(USART3, board_ring_peer()); }

/* ------------------------------------------------------------------- faults */

void fault_reset_c(uint32_t *frame, uint32_t exc_return);

void fault_reset_c(uint32_t *frame, uint32_t exc_return) {
    fault_capture(frame, exc_return);
    board_led_alert();
    /* Give the LED a moment, then reboot into the boot-time fail-safe path. */
    for (volatile uint32_t i = 0; i < 200000u; i++) {
    }
    NVIC_SystemReset();
    for (;;) {
    }
}

#define FAULT_TRAMPOLINE(name)                    \
    void name(void) __attribute__((naked));       \
    void name(void) {                             \
        __asm volatile("tst lr, #4        \n"     \
                       "ite eq            \n"     \
                       "mrseq r0, msp     \n"     \
                       "mrsne r0, psp     \n"     \
                       "mov r1, lr        \n"     \
                       "b fault_reset_c   \n");   \
    }

FAULT_TRAMPOLINE(HardFault_Handler)
FAULT_TRAMPOLINE(MemManage_Handler)
FAULT_TRAMPOLINE(BusFault_Handler)
FAULT_TRAMPOLINE(UsageFault_Handler)

/* Silence -Wunused warnings for ISR names not otherwise referenced. */
void (*const g_vector_guard[])(void) = {SysTick_Handler, USART1_IRQHandler,
                                        USART3_IRQHandler, HardFault_Handler,
                                        MemManage_Handler, BusFault_Handler,
                                        UsageFault_Handler};
