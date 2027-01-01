/* Host-test shim: capture the last UART write so the test can hexdump it. */
#ifndef TL_SHIM_UART_H
#define TL_SHIM_UART_H

#include <stddef.h>
#include <stdint.h>

typedef int uart_port_t;

extern uint8_t tl_shim_uart_last[2048];
extern size_t tl_shim_uart_last_len;
extern int tl_shim_uart_write_calls;

int uart_write_bytes(uart_port_t uart_num, const void *src, size_t size);

#endif /* TL_SHIM_UART_H */
