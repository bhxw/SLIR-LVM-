/* Single-producer / single-consumer UART RX ring buffer (IRQ -> task). */
#ifndef UART_RING_H
#define UART_RING_H

#include <stdint.h>

#include "stm32f1xx.h" /* __DMB */

typedef struct {
    uint8_t *buf;
    uint16_t size; /* must be a power of two */
    volatile uint16_t head;
    volatile uint16_t tail;
    volatile uint32_t overflow;
    volatile uint32_t err_cnt;
} uart_ring_t;

static inline void uart_ring_init(uart_ring_t *r, uint8_t *storage, uint16_t size) {
    r->buf = storage;
    r->size = size;
    r->head = 0;
    r->tail = 0;
    r->overflow = 0;
    r->err_cnt = 0;
}

/* Called from the USART ISR. Returns 0 when the ring is full (byte dropped). */
static inline int uart_ring_push_isr(uart_ring_t *r, uint8_t b) {
    uint16_t next = (uint16_t)((r->head + 1u) & (uint16_t)(r->size - 1u));
    if (next == r->tail) {
        r->overflow++;
        return 0;
    }
    r->buf[r->head] = b;
    __DMB();
    r->head = next;
    return 1;
}

static inline int uart_ring_pop(uart_ring_t *r, uint8_t *b) {
    if (r->tail == r->head) return 0;
    *b = r->buf[r->tail];
    __DMB();
    r->tail = (uint16_t)((uint16_t)(r->tail + 1u) & (uint16_t)(r->size - 1u));
    return 1;
}

static inline uint16_t uart_ring_count(const uart_ring_t *r) {
    return (uint16_t)((r->head - r->tail) & (uint16_t)(r->size - 1u));
}

#endif /* UART_RING_H */
